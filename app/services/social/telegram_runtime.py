"""Private bounded read-only MTProto adapter for queued collection and discovery.

No login, send, join, leave, file sessions, exported senders, application RPC
retries, reconnect, flood sleep or raw-client escape. Telethon transport
acknowledgements and protocol retransmission are NOT application-level
exactly-once guarantees.
"""

from __future__ import annotations

import asyncio
import logging
import math
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Sequence

from sqlalchemy import text

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import PersonalConnectorAuthorization as Authorization
from app.models import WorkspaceAuthorizationGrant as Grant
from app.services.connections.visibility import provider_allowed
from app.services.social.connector_authorizations import (
    AuthorizationUnavailable,
    _decode_telegram_material,
)
from app.services.social.credentials import AuthorizationRequired
from app.services.social.rate_limit import SourceRateLimited, telegram_flood_wait_seconds
from app.services.social.telegram_account_lock import (
    _ACCOUNT_LOCK_NAMESPACE,
    _MAX_ACCOUNT_ID,
    TelegramAccountBusy,
)
from app.services.social.telegram_grant_access import (
    owned_actor_connections,
    owned_actor_grants,
    source_grant_selection,
)
from app.services.social.telegram_queue_selection import TelegramJobRequeueRequired
from app.services.social.telegram_runtime_fence import _locked_runtime

_HARD_ITEM_LIMIT = 1000
_DISCONNECT_SECONDS = 5
_MAX_RETRY_AFTER = 2**31 - 1
_ACTOR_READ_TIMEOUT_SECONDS = 45
_ACTOR_MAX_REQUESTS = 40
_ACTOR_PER_REQUEST_SECONDS = 10


class _ProviderFloodWait(Exception):
    """Private, sanitized signal after the request fence has rechecked authority."""

    def __init__(self, retry_after):
        self.retry_after = retry_after
        super().__init__("telegram_rate_limited")


def _read_only_rpc_types(functions) -> tuple[tuple[type, ...], tuple[type, ...]]:
    """Strict read-only MTProto RPC allowlist (zero write/send/join/leave RPCs)."""
    candidates = [
        getattr(getattr(functions, "users", None), "GetUsersRequest", None),
        getattr(getattr(functions, "contacts", None), "ResolveUsernameRequest", None),
        getattr(getattr(functions, "contacts", None), "SearchRequest", None),
        getattr(getattr(functions, "channels", None), "GetChannelsRequest", None),
        getattr(getattr(functions, "channels", None), "GetFullChannelRequest", None),
        getattr(getattr(functions, "messages", None), "GetChatsRequest", None),
        getattr(getattr(functions, "messages", None), "GetHistoryRequest", None),
        getattr(getattr(functions, "messages", None), "GetDiscussionMessageRequest", None),
        getattr(getattr(functions, "messages", None), "GetRepliesRequest", None),
        getattr(getattr(functions, "messages", None), "SearchRequest", None),
        getattr(getattr(functions, "messages", None), "SearchGlobalRequest", None),
    ]
    metered_candidates = [
        getattr(getattr(functions, "messages", None), "GetHistoryRequest", None),
        getattr(getattr(functions, "messages", None), "GetDiscussionMessageRequest", None),
        getattr(getattr(functions, "messages", None), "GetRepliesRequest", None),
        getattr(getattr(functions, "messages", None), "SearchRequest", None),
        getattr(getattr(functions, "messages", None), "SearchGlobalRequest", None),
        getattr(getattr(functions, "contacts", None), "SearchRequest", None),
    ]
    allowed = tuple(cls for cls in candidates if isinstance(cls, type))
    metered = tuple(cls for cls in metered_candidates if isinstance(cls, type))
    return allowed, metered


async def _send_guarded(delegate, fence, request, ordered, *, history_request=False):
    """Only metered read RPC long waits defer; setup/identity failures stay fail-closed."""
    deferred = None
    result = None
    from app.services.task_search_batches import current_batch

    if batch := current_batch.get():
        await batch.request()
    async with fence._request():
        try:
            result = await delegate.send(request, ordered=ordered)
        except Exception as error:
            if not history_request:
                raise
            try:
                seconds = telegram_flood_wait_seconds(error)
            except OverflowError:
                seconds = math.inf
            if seconds is None or seconds <= float(settings.SOCIAL_RATE_LIMIT_MAX_WAIT):
                raise
            # Omit unrepresentable/unbounded hints rather than invent a shorter wait.
            deferred = (seconds if math.isfinite(seconds) and seconds <= _MAX_RETRY_AFTER else None,)
    if deferred is not None:
        raise _ProviderFloodWait(deferred[0]) from None
    return result


def _is_connect_config_request(request, *, functions, layer: int, connecting: bool) -> bool:
    """Recognize only Telethon's pinned connect envelope for its read-only config RPC."""
    if not connecting or type(request) is not functions.InvokeWithLayerRequest or request.layer != layer:
        return False
    request = request.query
    if type(request) is not functions.InvokeWithoutUpdatesRequest:
        return False
    request = request.query
    if type(request) is not functions.InitConnectionRequest:
        return False
    return type(request.query) is functions.help.GetConfigRequest


def _build_client(material, fence):
    """All application submissions, including connect's config RPC, use send gate.

    Keep library imports lazy. Do not use the legacy vault/session builder. Only
    an already-present in-memory auth key is accepted: this is not onboarding.
    """
    from telethon import TelegramClient, utils
    from telethon.sessions import StringSession
    from telethon.tl import functions
    from telethon.tl.alltlobjects import LAYER

    allowed, metered = _read_only_rpc_types(functions)
    silent = logging.Logger("telegram.runtime.private", level=logging.CRITICAL + 1)
    silent.addHandler(logging.NullHandler())
    silent.propagate = False

    class _GatedSender:
        __slots__ = ("_delegate",)

        def __init__(self, delegate):
            self._delegate = delegate

        def __getattr__(self, name):
            return getattr(self._delegate, name)

        def send(self, request, ordered=False):
            # Return a coroutine, NOT create_task: authorization is task-bound.
            return self._send(request, ordered)

        async def _send(self, request, ordered):
            # Telethon 1.45.0 connect sends exactly
            # InvokeWithLayer(InvokeWithoutUpdates(InitConnection(GetConfig))).
            # Do not unwrap general nested containers or accept forged layers.
            connect_config = _is_connect_config_request(
                request, functions=functions, layer=LAYER, connecting=client._runtime_connecting
            )
            base = request
            if not connect_config and type(base) is functions.InvokeWithoutUpdatesRequest:
                base = base.query
            if not connect_config and type(base) not in allowed:
                raise AuthorizationUnavailable()
            # Connect and identity/entity resolution cannot certify that a source
            # is merely rate-limited. Defer only metered history/search/reply RPCs.
            history_request = not client._runtime_connecting and type(base) in metered
            return await _send_guarded(self._delegate, fence, request, ordered, history_request=history_request)

    class _ReadOnlyClient(TelegramClient):
        async def _call(self, sender, request, ordered=False, flood_sleep_threshold=None):
            # Deliberately don't call Telethon._call: even request_retries=0 can
            # sleep on server errors, and its migration path switches DC. Resolve
            # may issue nested RPCs; those go through this same allowlist/gate.
            if sender is not self._sender or not isinstance(request, allowed):
                raise AuthorizationUnavailable()
            await request.resolve(self, utils)
            result = await sender.send(functions.InvokeWithoutUpdatesRequest(request), ordered=ordered)
            await utils.maybe_async(self.session.process_entities(result))
            return result

        async def _on_login(self, user):
            # connect() normally initializes updates with an unrelated GetState
            # RPC. No update receiver/catch-up/keepalive work is allowed here.
            self._authorized = True
            self._mb_entity_cache.set_self_user(user.id, user.bot, user.access_hash)
            return user

        async def _update_loop(self):
            return

        async def _keepalive_loop(self):
            return

        async def _switch_dc(self, new_dc):
            raise AuthorizationUnavailable()

        async def _borrow_exported_sender(self, dc_id):
            raise AuthorizationUnavailable()

    session = StringSession(material.session)
    if session.auth_key is None or not session.auth_key.key:
        raise AuthorizationUnavailable()
    client = _ReadOnlyClient(
        session,
        material.api_id,
        material.api_hash,
        request_retries=0,
        connection_retries=0,
        retry_delay=0,
        auto_reconnect=False,
        timeout=10,
        flood_sleep_threshold=0,
        receive_updates=False,
        catch_up=False,
        base_logger=silent,
    )
    client._runtime_connecting = False
    client._sender = _GatedSender(client._sender)
    return client


async def _disconnect(client):
    """No shielded orphan task: close this private client in the owning task."""
    try:
        async with asyncio.timeout(_DISCONNECT_SECONDS):
            # Public disconnect() spawns a shielded task. The private coroutine
            # keeps cleanup awaited/bounded; it sends no application RPC.
            await client._disconnect_coro()
    except asyncio.CancelledError:
        raise
    except Exception:
        raise AuthorizationUnavailable() from None


def _date_bound(value):
    """Bounded date parser without logging invalid values or widening a window."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, time())
    elif type(value) is str and len(value) <= 64:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise AuthorizationUnavailable() from None
    else:
        raise AuthorizationUnavailable()
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


async def _collect_post_comments(
    client,
    fence,
    target,
    normalizer,
    source,
    posts: list[dict[str, Any]],
    *,
    max_per_post: int,
    total_cap: int,
    comments_out: dict[str, Any],
) -> list[dict[str, Any]]:
    """Bounded read-only comment pull via MTProto discussion replies."""
    per_post = max(1, min(int(max_per_post or 50), 200))
    total = max(1, min(int(total_cap or 500), _HARD_ITEM_LIMIT))
    collected: list[dict[str, Any]] = []
    posts_checked = 0
    errors = 0
    per_post_limit_reached = False
    limit_reached = False

    from app.services.task_search_batches import current_batch

    budget = current_batch.get()
    for post in posts:
        if len(collected) >= total:
            limit_reached = True
            break
        raw_id = post.get("id")
        if raw_id is None or not str(raw_id).isdigit():
            continue
        reply_count = int(post.get("comments") or 0)
        availability = post.get("metric_availability") or {}
        key = str(post.get("external_id") or post.get("id"))
        if reply_count <= 0 and availability.get("comments") is True:
            if budget:
                budget.replies.pop(key, None)
            continue
        post_id = int(raw_id)
        remaining = total - len(collected)
        cap = min(per_post, remaining)
        state = budget.replies.setdefault(key, {}) if budget else {}
        if budget:
            cap = min(cap, budget.left("comments"), budget.comment_capacity - len(collected))
            if cap <= 0:
                limit_reached = True
                budget.reason = "unknown"
                break
        posts_checked += 1
        post_comments = 0
        raw = 0
        try:
            parent_target = target
            if parent_target is None:
                ref = post.get("source_external_id")
                if not ref:
                    raise AuthorizationUnavailable()
                parent_target = normalizer._entity_ref(ref)
            offset = {"offset_id": state["offset"]} if state.get("offset") else {}
            async for reply in client.iter_messages(parent_target, reply_to=post_id, limit=cap, wait_time=0, **offset):
                await fence._inspect()
                if budget:
                    budget.take("comments", 1)
                    raw += 1
                    state["offset"] = reply.id
                comment_item = normalizer._normalize_comment(reply, source, post)
                if comment_item is None:
                    continue
                collected.append(comment_item)
                post_comments += 1
                if len(collected) >= total:
                    limit_reached = True
                    break
            if budget:
                # Count replies before normalization. Filtered rows consume the
                # allowance and still advance the exclusive Telegram message ID.
                if raw >= cap:
                    budget.reason = "unknown"
                    limit_reached = True
                else:
                    budget.replies.pop(key, None)
            elif post_comments >= per_post:
                per_post_limit_reached = True
        except _ProviderFloodWait:
            raise
        except asyncio.CancelledError:
            raise
        except AuthorizationUnavailable:
            raise
        except Exception:
            errors += 1

    comments_out.update(
        {
            "posts": posts_checked,
            "count": len(collected),
            "errors": errors,
            "limit_reached": limit_reached,
            "per_post_limit_reached": per_post_limit_reached,
        }
    )
    return collected


async def _history(
    client,
    fence,
    source,
    limit,
    *,
    include_comments: bool = False,
    comment_max_per_post: int = 50,
    comment_total: int = 500,
    search_query: str | None = None,
    target_external_id: str | None = None,
    comments_out: dict[str, Any] | None = None,
):
    """Read pinned (or derived discovery) target messages with optional bounded comments.

    A max-ID cursor MUST NOT acknowledge a newest-first capped slice: that
    would permanently skip unread messages between the old cursor and the cap.
    """
    from app.services.monitoring.staging import cursor_value
    from app.services.social.tg_client import TelegramClient as Normalizer

    if source_grant_selection(source) != fence._pin.selection:
        raise AuthorizationUnavailable()
    await fence._inspect()
    me = await client.get_me()
    if (
        me is None
        or type(me.id) is not int
        or me.id <= 0
        or getattr(me, "bot", False)
        or fence._subject_key != str(me.id)
    ):
        raise AuthorizationUnavailable()
    # _resolve_entity logs provider exception details, so do NOT use it here.
    source_type = getattr(source.source_type, "db_value", getattr(source.source_type, "value", source.source_type))
    global_search = str(source_type).lower() == "search" and not target_external_id
    query = (search_query or "").strip()
    if global_search and not query:
        raise AuthorizationUnavailable()
    target = None
    if not global_search:
        resolved_ref = target_external_id or fence._pin.selection.external_id
        target = await client.get_entity(Normalizer._entity_ref(resolved_ref))
        if target is None:
            raise AuthorizationUnavailable()
        if target_external_id and not getattr(target, "username", None):
            # Discovery is a public search, not an invitation to read private dialogs.
            raise AuthorizationUnavailable()
        if target_external_id and not (getattr(target, "broadcast", False) or getattr(target, "megagroup", False)):
            raise AuthorizationUnavailable()
    normalizer = Normalizer(None)
    params = source.params or {}
    # Bot API push and personal history have different admission cursors.
    watermark = 0 if (target_external_id or global_search) else cursor_value(params.get("telegram_l2_last_item_id"))
    scheduled = getattr(source, "search_bounds", None)
    if scheduled or params.get("force_refresh") is True:
        watermark = 0
    dates = params.get("cli_dates") or {}
    if type(dates) is not dict:
        raise AuthorizationUnavailable()
    start = _date_bound(dates.get("start_date") or getattr(source, "date_from", None)) if not watermark else None
    end = _date_bound(dates.get("end_date"))
    if start is not None and end is not None and start > end:
        raise AuthorizationUnavailable()
    iter_kwargs: dict[str, Any] = {
        "limit": limit,
        "min_id": watermark,
        "offset_date": start,
        "reverse": True,
        "wait_time": 0,
    }
    clean_query = (search_query or "").strip()
    if global_search:
        # SearchGlobal is newest-first and has no monotonic, cross-peer message cursor.
        iter_kwargs = {"limit": limit, "wait_time": 0}
    if scheduled:
        # SearchGlobal and history both support an exclusive upper date.
        # Count the *raw* stream, including filtered and unsupported messages.
        iter_kwargs = {"limit": min(limit + 1, _HARD_ITEM_LIMIT), "offset_date": scheduled[1], "wait_time": 0}
    from app.services.task_search_batches import current_batch

    budget = current_batch.get()
    if budget:
        iter_kwargs["limit"] = min(limit, budget.left("scanned"), budget.left("saved"), _HARD_ITEM_LIMIT)
        if global_search and budget.feed.get("upper"):
            iter_kwargs["offset_date"] = datetime.fromisoformat(budget.feed["upper"])
        if not global_search and budget.feed.get("offset"):
            iter_kwargs["offset_id"] = budget.feed["offset"]
    if clean_query:
        iter_kwargs["search"] = clean_query
    items = []
    scanned = 0
    async for message in client.iter_messages(target, **iter_kwargs):
        # Cached pages also get a fresh check before retaining each item; actual
        # paginated RPCs are independently gated at sender.send.
        await fence._inspect()
        published = _date_bound(getattr(message, "date", None))
        if published is None:
            raise AuthorizationUnavailable()
        if budget:
            budget.take("scanned", 1)
            if published < start:
                break
            scanned += 1
            if global_search:
                # No global ordering across peers at a timestamp. Include the entire boundary second again.
                budget.feed["upper"] = (published + timedelta(seconds=1)).isoformat()
            else:
                budget.feed["offset"] = message.id
        elif scheduled:
            if published < start:
                break
            scanned += 1
            if scanned > limit or scanned == _HARD_ITEM_LIMIT:
                source.search_full = True
                return []
        if end is not None and published > end:
            if global_search or scheduled:
                continue
            break
        if start is not None and published < start:
            continue
        item = normalizer._normalize_message(message, source)
        if item is not None:
            if global_search or target_external_id:
                peer = getattr(message, "chat_id", None)
                if type(peer) is not int or peer >= 0:
                    continue
                if global_search:
                    chat = getattr(message, "chat", None)
                    if not getattr(chat, "username", None) or not (
                        getattr(chat, "broadcast", False) or getattr(chat, "megagroup", False)
                    ):
                        continue
                item["source_external_id"] = str(peer)
                item["external_id"] = f"{peer}_{message.id}"
            items.append(item)
    if budget:
        if scanned == iter_kwargs["limit"]:
            source.search_full = True
            if global_search and budget.feed["upper"] == iter_kwargs["offset_date"].isoformat():
                budget.reason = "unknown"
        items = budget.parents(items)
    if include_comments and items:
        summary: dict[str, Any] = {
            "posts": 0,
            "count": 0,
            "errors": 0,
            "limit_reached": False,
            "per_post_limit_reached": False,
        }
        comments = await _collect_post_comments(
            client,
            fence,
            target,
            normalizer,
            source,
            list(items),
            max_per_post=comment_max_per_post,
            total_cap=comment_total,
            comments_out=summary,
        )
        items.extend(comments)
        if comments_out is not None:
            comments_out.update(summary)
    await fence._inspect()
    return items


class _TelegramReadBatch:
    __slots__ = ("_fence", "_items", "_comments", "_active", "_admitted")

    def __init__(self, fence, items, comments=None):
        self._fence = fence
        self._items = items
        self._comments = comments
        self._active = True
        self._admitted = False

    def __repr__(self):
        return "<TelegramReadBatch>"

    def __reduce_ex__(self, protocol):
        raise TypeError("telegram_batch_not_serializable")

    def _close(self):
        self._active = False
        self._items.clear()

    @asynccontextmanager
    async def _admission(self):
        """Trusted staging code must write ONLY in the yielded transaction.

        No model/provider/send work inside this scope. A retained Python copy is
        not revocable and must never be treated as a permit by callers.
        """
        self._fence._require_owner()
        if not self._active or self._admitted:
            raise AuthorizationUnavailable()
        # One attempt only, including commit-unknown failures.
        self._admitted = True
        async with self._fence._output_transaction() as session:
            yield session, tuple(self._items)


@asynccontextmanager
async def _telegram_history_batch(
    selection,
    claim,
    source,
    *,
    limit,
    include_comments: bool = False,
    comment_max_per_post: int = 50,
    comment_total: int = 500,
    search_query: str | None = None,
    target_external_id: str | None = None,
):
    """Private entry point; the collector requires its default-OFF rollout gate."""
    batch = None
    items = []
    comments_summary: dict[str, Any] | None = {} if include_comments else None
    deferred = None
    try:
        if type(limit) is not int or not 0 < limit <= _HARD_ITEM_LIMIT:
            raise AuthorizationUnavailable()
        async with _locked_runtime(selection, claim) as fence:
            async with fence._guard._setup_material() as material:
                client = _build_client(material, fence)
                try:
                    await fence._inspect()
                    client._runtime_connecting = True
                    async with asyncio.timeout(20):
                        await client.connect()
                    client._runtime_connecting = False
                    await fence._inspect()
                    items = await _history(
                        client,
                        fence,
                        source,
                        limit,
                        include_comments=include_comments,
                        comment_max_per_post=comment_max_per_post,
                        comment_total=comment_total,
                        search_query=search_query,
                        target_external_id=target_external_id,
                        comments_out=comments_summary,
                    )
                except _ProviderFloodWait as error:
                    deferred = (error.retry_after,)
                finally:
                    client._runtime_connecting = False
                    await _disconnect(client)
            await fence._inspect()
            if deferred is None:
                batch = _TelegramReadBatch(fence, items, comments=comments_summary if include_comments else None)
                try:
                    yield batch
                finally:
                    batch._close()
    except asyncio.CancelledError:
        raise
    except TelegramJobRequeueRequired:
        raise
    except Exception:
        raise AuthorizationUnavailable() from None
    finally:
        items.clear()
    if deferred is not None:
        raise SourceRateLimited("telegram", deferred[0]) from None


# ---------------------------------------------------------------------------
# Bounded actor-grant read-only runtime for interactive discovery & profiles
# ---------------------------------------------------------------------------


class _EphemeralMaterial:
    __slots__ = ("api_id", "api_hash", "session")

    def __init__(self, values: dict[str, Any]):
        self.api_id = values["api_id"]
        self.api_hash = values["api_hash"]
        self.session = values["session"]

    def __repr__(self):
        return "<EphemeralTelegramMaterial>"

    def _close(self):
        self.api_id = 0
        self.api_hash = ""
        self.session = ""


class _ActorReadFence:
    """Bounded read-only fence for actor-initiated Telegram discovery/search."""

    __slots__ = (
        "_session",
        "_tenant_id",
        "_actor_id",
        "_grant_id",
        "_authorization_id",
        "_revision",
        "_subject_key",
        "_owner",
        "_deadline",
        "_requests",
        "_closed",
    )

    def __init__(
        self,
        session,
        *,
        tenant_id: int,
        actor_id: int,
        grant_id: int,
        authorization_id: int,
        revision: int,
        subject_key: str,
        deadline: float,
    ):
        self._session = session
        self._tenant_id = tenant_id
        self._actor_id = actor_id
        self._grant_id = grant_id
        self._authorization_id = authorization_id
        self._revision = revision
        self._subject_key = subject_key
        self._owner = asyncio.current_task()
        self._deadline = deadline
        self._requests = 0
        self._closed = False

    def __repr__(self):
        return "<TelegramActorReadFence>"

    def _close(self):
        self._closed = True

    def _require_owner(self):
        if asyncio.current_task() is not self._owner:
            self._close()
            raise AuthorizationUnavailable()
        if self._closed or asyncio.get_running_loop().time() >= self._deadline:
            self._close()
            raise AuthorizationUnavailable()

    async def _inspect(self):
        self._require_owner()
        if not await provider_allowed(session, self._actor_id, "telegram"):
            raise AuthorizationUnavailable()
        stmt = owned_actor_grants(self._tenant_id, self._actor_id, Grant.id).where(
            Grant.id == self._grant_id,
            Grant.authorization_id == self._authorization_id,
            Grant.authorization_revision == self._revision,
            Authorization.subject_key == self._subject_key,
        )
        ok = (await self._session.execute(stmt)).scalar_one_or_none()
        if ok != self._grant_id:
            self._close()
            raise AuthorizationUnavailable()

    @asynccontextmanager
    async def _request(self):
        await self._inspect()
        if self._requests >= _ACTOR_MAX_REQUESTS:
            self._close()
            raise AuthorizationUnavailable()
        self._requests += 1
        remaining = min(_ACTOR_PER_REQUEST_SECONDS, max(0.1, self._deadline - asyncio.get_running_loop().time()))
        async with asyncio.timeout(remaining):
            yield
        await self._inspect()


def _positive_id(value: Any) -> int:
    if type(value) is not int or value <= 0:
        raise AuthorizationUnavailable()
    return value


async def telegram_connection_catalog(*, tenant_id: int, actor_id: int) -> dict[str, Any]:
    """Metadata-only catalog of active Telegram workspace grants for the actor.

    NEVER selects or decrypts ``PersonalConnectorAuthorization.secret_encrypted``.
    """
    tid = _positive_id(tenant_id)
    uid = _positive_id(actor_id)
    async with async_session_maker() as session:
        rows = await owned_actor_connections(session, tid, uid)
    connections = [{**row, "label": f"Telegram #{row['grant_id']}", "is_own": True} for row in rows]
    return {
        "connected": bool(connections),
        "runtime_enabled": bool(settings.TELEGRAM_ACCOUNT_RUNTIME_ENABLED),
        "connections": connections,
        "settings_url": "/web/settings/telegram-accounts/workspace",
    }


@asynccontextmanager
async def _locked_actor_telegram_client(
    *,
    tenant_id: int,
    actor_id: int,
    grant_id: int | None = None,
    authorization_revision: int | None = None,
):
    """Acquire an advisory-locked, read-only MTProto client for an active workspace grant."""
    if not settings.TELEGRAM_ACCOUNT_RUNTIME_ENABLED:
        raise AuthorizationRequired(
            "Личный доступ Telegram ещё не включён",
            platform="telegram",
            hint="Подключите Telegram в настройках пространства и включите runtime.",
        )
    tid = _positive_id(tenant_id)
    uid = _positive_id(actor_id)
    if grant_id is not None:
        _positive_id(grant_id)

    deferred: tuple[Any] | None = None
    material: _EphemeralMaterial | None = None
    client = None
    fence: _ActorReadFence | None = None

    async with async_session_maker() as session, session.begin():
        # The read-committed transaction and advisory lock are security requirements.
        # Unsupported database/lock failures must not silently permit transport.
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ ONLY"))
        await session.execute(text("SET LOCAL statement_timeout = '5s'"))
        if not await provider_allowed(session, uid, "telegram"):
            raise AuthorizationUnavailable()
        stmt = owned_actor_grants(tid, uid, Grant, Authorization).order_by(Grant.id).limit(2)
        if authorization_revision is not None:
            stmt = stmt.where(Grant.authorization_revision == _positive_id(authorization_revision))
        if grant_id is not None:
            stmt = stmt.where(Grant.id == grant_id)
        rows = (await session.execute(stmt)).all()
        if len(rows) != 1:
            raise AuthorizationRequired(
                "Нет подключённого Telegram-аккаунта в пространстве",
                platform="telegram",
                hint="Подключите Telegram в разделе «Настройки → Telegram в пространстве».",
            )
        grant, auth = rows[0]
        account_id = auth.id
        if type(account_id) is not int or not 0 < account_id <= _MAX_ACCOUNT_ID:
            raise AuthorizationUnavailable()
        acquired = await session.scalar(
            text("SELECT pg_try_advisory_xact_lock(:namespace, :account)"),
            {"namespace": _ACCOUNT_LOCK_NAMESPACE, "account": account_id},
        )
        if acquired is not True:
            raise TelegramAccountBusy()
        decoded = _decode_telegram_material(auth)
        material = _EphemeralMaterial(decoded)
        deadline = asyncio.get_running_loop().time() + _ACTOR_READ_TIMEOUT_SECONDS
        fence = _ActorReadFence(
            session,
            tenant_id=tid,
            actor_id=uid,
            grant_id=grant.id,
            authorization_id=auth.id,
            revision=auth.revision,
            subject_key=str(auth.subject_key),
            deadline=deadline,
        )
        try:
            client = _build_client(material, fence)
            await fence._inspect()
            client._runtime_connecting = True
            async with asyncio.timeout(20):
                await client.connect()
            client._runtime_connecting = False
            await fence._inspect()
            me = await client.get_me()
            if (
                me is None
                or type(me.id) is not int
                or me.id <= 0
                or getattr(me, "bot", False)
                or str(me.id) != fence._subject_key
            ):
                raise AuthorizationUnavailable()
            yield client, fence
        except _ProviderFloodWait as error:
            deferred = (error.retry_after,)
        finally:
            if client is not None:
                client._runtime_connecting = False
                await _disconnect(client)
            if fence is not None:
                fence._close()
            if material is not None:
                material._close()

    if deferred is not None:
        raise SourceRateLimited("telegram", deferred[0]) from None


def _safe_tg_href(username: str | None, entity_id: int | None = None, *, is_user: bool = False) -> str | None:
    handle = (username or "").strip().lstrip("@")
    if handle and handle.replace("_", "").isalnum():
        return f"https://t.me/{handle}"
    if is_user and isinstance(entity_id, int) and entity_id > 0:
        return f"tg://user?id={entity_id}"
    return None


def _candidate_from_chat(chat: Any) -> dict[str, Any] | None:
    raw_id = getattr(chat, "id", None)
    if type(raw_id) is not int or raw_id <= 0:
        return None
    title = (getattr(chat, "title", None) or "").strip()
    username = (getattr(chat, "username", None) or "").strip().lstrip("@") or None
    is_broadcast = bool(getattr(chat, "broadcast", False))
    is_megagroup = bool(getattr(chat, "megagroup", False))
    is_channel = is_broadcast or is_megagroup or type(chat).__name__ == "Channel"
    external_id = f"-100{raw_id}" if is_channel else f"-{raw_id}"
    kind = "channel" if is_broadcast else "group"
    members = getattr(chat, "participants_count", None)
    return {
        "id": external_id,
        "external_id": external_id,
        "name": title or (f"@{username}" if username else f"Telegram {external_id}"),
        "screen_name": username,
        "type": kind,
        "members_count": int(members) if isinstance(members, int) and members >= 0 else None,
        "description": (getattr(chat, "about", None) or "").strip() or None,
        "href": _safe_tg_href(username, raw_id, is_user=False),
        "verified": bool(getattr(chat, "verified", False)),
    }


def _candidate_from_user(user: Any) -> dict[str, Any] | None:
    raw_id = getattr(user, "id", None)
    if type(raw_id) is not int or raw_id <= 0 or getattr(user, "deleted", False):
        return None
    first = (getattr(user, "first_name", None) or "").strip()
    last = (getattr(user, "last_name", None) or "").strip()
    username = (getattr(user, "username", None) or "").strip().lstrip("@") or None
    full_name = " ".join(part for part in (first, last) if part) or (f"@{username}" if username else f"User {raw_id}")
    return {
        "id": str(raw_id),
        "external_id": str(raw_id),
        "name": full_name,
        "screen_name": username,
        "type": "user",
        "members_count": None,
        "description": (getattr(user, "about", None) or "").strip() or None,
        "href": _safe_tg_href(username, raw_id, is_user=True),
        "verified": bool(getattr(user, "verified", False)),
        "is_bot": bool(getattr(user, "bot", False)),
    }


async def telegram_actor_search_entities(
    *,
    tenant_id: int,
    actor_id: int,
    query: str,
    kind: str = "all",
    limit: int = 30,
    grant_id: int | None = None,
    authorization_revision: int | None = None,
) -> list[dict[str, Any]]:
    """Read-only Telegram entity search via MTProto contacts.Search / ResolveUsername."""
    clean_query = (query or "").strip()
    if not clean_query:
        return []
    cap = max(1, min(int(limit or 30), 100))
    from telethon.tl import functions

    results: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(item: dict[str, Any] | None) -> None:
        if not item:
            return
        ext = str(item.get("external_id") or "")
        if not ext or ext in seen:
            return
        item_kind = item.get("type")
        if kind == "user" and item_kind != "user":
            return
        if kind in {"channel", "group", "community"} and item_kind == "user":
            return
        if kind == "channel" and item_kind != "channel":
            return
        seen.add(ext)
        results.append(item)

    async with _locked_actor_telegram_client(
        tenant_id=tenant_id, actor_id=actor_id, grant_id=grant_id, authorization_revision=authorization_revision
    ) as (
        client,
        fence,
    ):
        # Direct @username or t.me/handle lookup when query resembles a handle.
        handle_candidate = clean_query
        if "t.me/" in handle_candidate:
            handle_candidate = handle_candidate.split("t.me/", 1)[1].split("/", 1)[0].split("?", 1)[0]
        handle_candidate = handle_candidate.lstrip("@").strip()
        if handle_candidate and len(handle_candidate) >= 4 and handle_candidate.replace("_", "").isalnum():
            try:
                resolved = await client(functions.contacts.ResolveUsernameRequest(username=handle_candidate))
                await fence._inspect()
                for chat in getattr(resolved, "chats", None) or []:
                    _add(_candidate_from_chat(chat))
                for user in getattr(resolved, "users", None) or []:
                    _add(_candidate_from_user(user))
            except _ProviderFloodWait:
                raise
            except AuthorizationUnavailable:
                raise
            except Exception:
                pass

        found = await client(functions.contacts.SearchRequest(q=clean_query, limit=cap))
        await fence._inspect()
        for chat in getattr(found, "chats", None) or []:
            _add(_candidate_from_chat(chat))
            if len(results) >= cap:
                break
        if len(results) < cap:
            for user in getattr(found, "users", None) or []:
                _add(_candidate_from_user(user))
                if len(results) >= cap:
                    break

    return results[:cap]


async def telegram_actor_search_posts(
    *,
    tenant_id: int,
    actor_id: int,
    query: str,
    since=None,
    until=None,
    limit: int = 50,
    owner_ids: Sequence[str] | None = None,
    grant_id: int | None = None,
    authorization_revision: int | None = None,
) -> list[dict[str, Any]]:
    """Read-only Telegram post/message search scoped to owner_ids or global."""
    from app.services.social.tg_client import TelegramClient as Normalizer

    clean_query = (query or "").strip()
    if not clean_query:
        return []
    cap = max(1, min(int(limit or 50), 200))
    start = _date_bound(since)
    end = _date_bound(until)
    normalizer = Normalizer(None)
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    async with _locked_actor_telegram_client(
        tenant_id=tenant_id, actor_id=actor_id, grant_id=grant_id, authorization_revision=authorization_revision
    ) as (
        client,
        fence,
    ):
        targets: list[tuple[str | None, Any]] = []
        if owner_ids:
            for raw_owner in list(owner_ids)[:15]:
                ref_str = str(raw_owner or "").strip()
                if not ref_str:
                    continue
                try:
                    entity = await client.get_entity(Normalizer._entity_ref(ref_str))
                    await fence._inspect()
                    if entity is not None:
                        targets.append((ref_str, entity))
                except _ProviderFloodWait:
                    raise
                except AuthorizationUnavailable:
                    raise
                except Exception:
                    continue
        else:
            targets.append((None, None))

        for ref_str, entity in targets:
            if len(items) >= cap:
                break
            remaining = cap - len(items)
            synthetic_source = SimpleNamespace(
                id=0,
                external_id=ref_str or "",
                source_type="channel",
                name=ref_str or "Telegram search",
            )
            async for message in client.iter_messages(entity, search=clean_query, limit=remaining, wait_time=0):
                await fence._inspect()
                published = _date_bound(getattr(message, "date", None))
                if published is None:
                    continue
                if end is not None and published > end:
                    continue
                if start is not None and published < start:
                    continue
                if entity is None:
                    chat = getattr(message, "chat", None)
                    peer = getattr(message, "chat_id", None)
                    if (
                        type(peer) is not int
                        or peer >= 0
                        or not getattr(chat, "username", None)
                        or not (getattr(chat, "broadcast", False) or getattr(chat, "megagroup", False))
                    ):
                        continue
                item = normalizer._normalize_message(message, synthetic_source)
                if item is None:
                    continue
                ext_id = str(item.get("external_id") or "")
                if ext_id in seen:
                    continue
                seen.add(ext_id)
                items.append(item)
                if len(items) >= cap:
                    break

    return items[:cap]


async def telegram_actor_fetch_comments(
    *,
    tenant_id: int,
    actor_id: int,
    chat_ref: str,
    post_id: int,
    limit: int = 50,
    grant_id: int | None = None,
    authorization_revision: int | None = None,
) -> list[dict[str, Any]]:
    """Read-only Telegram discussion replies for a single post."""
    from app.services.social.tg_client import TelegramClient as Normalizer

    clean_ref = (chat_ref or "").strip()
    if not clean_ref or type(post_id) is not int or post_id <= 0:
        return []
    cap = max(1, min(int(limit or 50), 200))
    normalizer = Normalizer(None)
    synthetic_source = SimpleNamespace(id=0, external_id=clean_ref, source_type="channel", name=clean_ref)
    synthetic_post = {"id": str(post_id), "external_id": f"{clean_ref}_{post_id}"}
    comments: list[dict[str, Any]] = []

    async with _locked_actor_telegram_client(
        tenant_id=tenant_id, actor_id=actor_id, grant_id=grant_id, authorization_revision=authorization_revision
    ) as (
        client,
        fence,
    ):
        entity = await client.get_entity(Normalizer._entity_ref(clean_ref))
        await fence._inspect()
        if entity is None:
            return []
        async for reply in client.iter_messages(entity, reply_to=post_id, limit=cap, wait_time=0):
            await fence._inspect()
            normalized = normalizer._normalize_comment(reply, synthetic_source, synthetic_post)
            if normalized is not None:
                comments.append(normalized)
            if len(comments) >= cap:
                break
    return comments


async def telegram_actor_fetch_profiles(
    *,
    tenant_id: int,
    actor_id: int,
    ids: Sequence[str],
    grant_id: int | None = None,
    authorization_revision: int | None = None,
) -> list[dict[str, Any]]:
    """Read-only Telegram entity profile lookup for up to 50 peer IDs/usernames."""
    from app.services.social.tg_client import TelegramClient as Normalizer

    refs = [str(item).strip() for item in ids if str(item or "").strip()][:50]
    if not refs:
        return []
    profiles: list[dict[str, Any]] = []
    seen: set[str] = set()

    async with _locked_actor_telegram_client(
        tenant_id=tenant_id, actor_id=actor_id, grant_id=grant_id, authorization_revision=authorization_revision
    ) as (
        client,
        fence,
    ):
        for ref in refs:
            try:
                entity = await client.get_entity(Normalizer._entity_ref(ref))
                await fence._inspect()
            except _ProviderFloodWait:
                raise
            except AuthorizationUnavailable:
                raise
            except Exception:
                continue
            if entity is None:
                continue
            candidate = (
                _candidate_from_user(entity)
                if getattr(entity, "first_name", None) is not None or type(entity).__name__ == "User"
                else _candidate_from_chat(entity)
            )
            if not candidate:
                continue
            ext_id = str(candidate["external_id"])
            if ext_id in seen:
                continue
            seen.add(ext_id)
            profiles.append(candidate)

    return profiles
