"""
VK API client for collecting posts, comments, and other content.

An official documentation: https://dev.vk.com/ru/reference
"""

import logging
from datetime import datetime, timezone
from typing import Any

from app.core.config import settings
from app.models import Source
from app.services.social.base import BaseClient
from app.services.social.credentials import AuthorizationRequired, NarrowedAccess, resolve_token
from app.services.social.owner import resolve_source_owner
from app.services.social.platform_config import require_platform_param
from app.types import SourceType
from app.utils.date_parsing import to_unix_timestamp, universal_date_parser
from app.utils.enum_helpers import get_enum_value

logger = logging.getLogger(__name__)


class VKSelectedRequestError(RuntimeError):
    """A bounded failure from an outbound request under pinned VK access."""


class VKClient(BaseClient):
    """
    Client for VK API integration.

    Supports:
    — Wall posts collection (wall.get)
    — Comments collection (wall.getComments)
    — User/Group information (users.get, groups.getById)

    Credentials come from the personal vault (`app.services.social.credentials`):
    `vk/user_token` (the workspace owner's, or the token_owner recorded on the
    source) first, then the env `VK_SERVICE_KEY` L1 token. The token is resolved
    once per run in `collect_data`.
    """

    # Filled by collect_data() before any request parameters are built.
    default_platform_key: str | None = "vk"
    _access_token: str | None = None
    # Resolved numeric external_id (screen_name -> id) for the current run.
    _resolved_external_id: str | None = None
    # Web user (users.id) whose L2 token this source collects with, from
    # Source.params["token_owner"]; None falls back to the workspace vault/env.
    _token_owner: int | None = None
    # Extended data from a `newsfeed.search` page (extended=1 returns profiles
    # and groups separately from items). Written per page and read while the
    # aggregated batch is normalised, so an author keeps its display name even
    # though `_build_paginated_response` only carries items.
    _profile_names: dict[int, str] | None = None
    _group_names: dict[int, str] | None = None
    # Optional owner whitelist for a SEARCH source: only posts whose wall is one
    # of these communities are kept. Applied during normalisation because
    # `newsfeed.search` has no owner parameter.
    _owner_ids_filter: set[str] | None = None
    _public_owners: set[int] | None = None
    public_coverage_limited: bool = False
    # Set when this run fell back to the deployment credential because the
    # owner's personal one was unusable: the collector reports it as a narrow,
    # successful collection rather than an error.
    narrowed_by: NarrowedAccess | None = None

    # Source.params["mode"] values (see docs/connectors/COLLECTION.md).
    MODE_API = "api"  # L1: service token only
    MODE_USER = "user"  # L2: user token only
    MODE_AUTO = "auto"  # default: L1, falling back to L2 on a layer-1 error

    # VK error codes that mean "the L1 (service) token cannot reach this source":
    # 15 — access denied (hidden wall/community), 5 — auth failed. These trigger
    # the automatic L1->L2 (service->user token) fallback in `auto` mode.
    L1_UNAVAILABLE_CODES = {15, 5}

    # VK error codes that mean "there is no such object" for the identity
    # resolvers (`groups.getById`, `users.get`): 100 — unknown id, 770 —
    # "cannot define the group by this id". Their answer reads as None
    # ("not found"); every other error propagates so a broken token is never
    # mistaken for a missing community.
    RESOLVE_NOT_FOUND_CODES = frozenset({100, 770})

    async def _make_request(self, method: str, params: dict) -> dict:
        from app.services.social.vk_task_access import selected_request_token, selected_task_access

        if method.startswith("messages."):
            raise PermissionError("vk_history_consent_required")
        if selected_task_access() is None:
            return await super()._make_request(method, params)
        # Never send a token from cached state, source mode or legacy resolution.
        token = await selected_request_token(method)
        try:
            response = await super()._make_request(method, {**params, "access_token": token}, form_data=True)
        except Exception as error:
            import httpx

            from app.services.social.rate_limit import http_rate_limit

            limit = http_rate_limit(error)
            if limit is not None:
                # Preserve bounded 429 retry/defer without retaining the original
                # request, provider body, token or exception message.
                request = httpx.Request("POST", "https://vk.invalid/selected")
                headers = {"Retry-After": str(limit[1])} if limit[1] is not None else {}
                response = httpx.Response(429, headers=headers, request=request)
                raise httpx.HTTPStatusError("vk_selected_rate_limited", request=request, response=response) from None
            raise VKSelectedRequestError("vk_selected_request_failed") from None
        error = response.get("error") if isinstance(response, dict) else None
        if isinstance(error, dict):
            code = error.get("error_code")
            code = code if type(code) is int else None
            if method in {"users.get", "groups.getById"} and code in self.RESOLVE_NOT_FOUND_CODES:
                return {"response": []}
            if code in {6, 9, 29}:
                return {"error": {"error_code": code, "error_msg": "rate_limited"}}
            # Provider descriptions can echo a token; only fixed codes may escape.
            reason = {
                5: "authorization",
                7: "permission",
                15: "access",
                6: "rate_limit",
                212: "comments_denied",
                1051: "profile",
            }.get(code, "provider")
            raise VKSelectedRequestError("vk_selected_" + reason + "_error")
        return response

    async def _scheduled_posts(self, source, method):
        """Prove a whole half-open interval before handing it to staging.

        Wall dates are client-side. Count raw rows for pagination even when
        most of a page is newer than the requested historical slice.
        """
        if method not in ("wall.get", "newsfeed.search"):
            raise VKSelectedRequestError("vk_search_method_unavailable")
        start, end = (int(bound.timestamp()) for bound in source.search_bounds)
        cap = source.params["collection"]["limit"]
        page_size = min(100, max(1, settings.SOCIAL_PAGE_SIZE))
        params = self._build_params(source, method)
        params.update(start_time=start, end_time=end)
        from app.services.task_search_batches import current_batch

        batch = current_batch.get()
        progress = batch.feed if batch else {}
        posts, cursors = {}, set()
        offset = progress.get("offset", 0)
        if progress.get("cursor"):
            params.pop("offset", None)
            params["start_from"] = progress["cursor"]
            cursors.add(progress["cursor"])
        old_total = progress.get("total")
        newsfeed = method == "newsfeed.search"
        if newsfeed and batch:
            # Only start_from is documented for global VK search. An old
            # numeric checkpoint must reconcile from the head with seen ids.
            params.pop("offset", None)
            if offset and "start_from" not in params:
                progress.clear()
                offset, old_total = 0, None
        if batch:
            batch.positions.clear()
        for _ in range(settings.SOCIAL_MAX_PAGES):
            if batch:
                page_size = min(page_size, batch.left("scanned"))
                if not page_size or not batch.left("requests"):
                    source.search_full = True
                    break
            params["count"] = page_size
            if "start_from" not in params and not (batch and newsfeed):
                params["offset"] = offset
            try:
                response = await self._fetch_page(method, dict(params))
            except VKSelectedRequestError as error:
                if (
                    batch
                    and "start_from" in params
                    and str(error)
                    not in {
                        "vk_selected_authorization_error",
                        "vk_selected_permission_error",
                        "vk_selected_access_error",
                    }
                ):
                    # An expired continuation cannot prove coverage. Restart from the frozen upper edge.
                    progress.clear()
                    source.search_full = True
                    batch.reason = "unknown"
                    break
                raise
            data = response.get("response") if isinstance(response, dict) else None
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise VKSelectedRequestError("vk_search_page_invalid")
            rows = self._extract_items_from_response(response)
            if batch:
                batch.take("scanned", len(rows))
            total = data.get("total_count") if method == "newsfeed.search" else data.get("count")
            if total is not None and (type(total) is not int or total < 0):
                raise VKSelectedRequestError("vk_search_count_invalid")
            if batch and newsfeed and total is not None:
                # Keep the greatest estimate across opaque cursors. A later
                # smaller value cannot prove coverage of the earlier window.
                old_total = total if old_total is None else max(old_total, total)
            if batch:
                await batch.record_page(
                    feed=progress,
                    offset=offset,
                    size=page_size,
                    total=total if newsfeed and old_total == total else None,
                    returned=len(rows),
                    cursor=data.get("next_from"),
                )
            if batch and offset and old_total is not None and total != old_total and not newsfeed:
                # An insertion/deletion can invalidate every offset. Reconcile from the head,
                # deduplicating against the previously committed identities.
                progress.clear()
                source.search_full = True
                batch.reason = "more"
                break
            if not newsfeed:
                old_total = total
            # An opaque newsfeed token can only replay a whole page. Count
            # every raw row again, but resume at the first unconfirmed post.
            resume_at = progress.pop("resume_at", None)
            past_start = False
            for position, row in enumerate(rows):
                if not isinstance(row, dict) or any(type(row.get(k)) is not int for k in ("id", "owner_id", "date")):
                    raise VKSelectedRequestError("vk_search_item_invalid")
                key = f"{row['owner_id']}_{row['id']}"
                if resume_at is not None:
                    if key != resume_at:
                        continue
                    resume_at = None
                if row["date"] < start and not row.get("is_pinned"):
                    past_start = True
                if start <= row["date"] < end:
                    posts[(row["owner_id"], row["id"])] = row
                    if batch:
                        batch.positions[key] = (
                            dict(progress, resume_at=key) if newsfeed else dict(offset=offset + position, total=total)
                        )
            if batch and resume_at is not None:
                # The replayed page shifted or the boundary item was deleted.
                progress.clear()
                source.search_full = True
                batch.reason = "unknown"
                break
            if len(posts) > cap:
                source.search_full = True
                if not batch:
                    return []
                source.task_limit = True
                omitted = list(posts.values())[cap]
                resume = batch.positions[f"{omitted['owner_id']}_{omitted['id']}"]
                progress.clear()
                progress.update(resume)
                posts = dict(list(posts.items())[:cap])
                break
            offset += len(rows)
            cursor = data.get("next_from") if method == "newsfeed.search" else None
            if cursor:
                if not isinstance(cursor, str) or cursor in cursors or not rows:
                    if batch:
                        source.search_full = True
                        batch.reason = "unknown"
                        progress.clear()
                        break
                    raise VKSelectedRequestError("vk_search_cursor_invalid")
                cursors.add(cursor)
                params.pop("offset", None)
                params["start_from"] = cursor
            elif (
                batch
                and newsfeed
                and (
                    len(rows) >= page_size
                    or offset >= 1000
                    or (total is None and (bool(rows) or old_total is not None))
                    or (total is not None and (offset != total or total != old_total))
                )
            ):
                # Neither a missing token nor VK's search ceiling proves exhaustion.
                source.search_full = True
                batch.hard_limit = "vk_cursor"
                batch.reason = "unknown"
                break
            elif (past_start and method == "wall.get") or (
                offset >= total if total is not None else len(rows) < page_size
            ):
                break
            elif not rows or "start_from" in params:
                raise VKSelectedRequestError("vk_search_page_incomplete")
            elif method == "newsfeed.search" and offset >= 1000:
                source.search_full = True
                if not batch:
                    return []
                batch.reason = "unknown"
                break
            progress.update(offset=offset, cursor=cursor, total=old_total if batch else total)
        else:
            source.search_full = True
            if not batch:
                return []
        eligible = [
            row
            for row in posts.values()
            if self._owner_ids_filter is None or str(row["owner_id"]) in self._owner_ids_filter
        ]
        normalized = self._normalize_response(self._build_paginated_response(eligible), source.source_type)
        if len(normalized) != len(eligible):
            raise VKSelectedRequestError("vk_search_page_incomplete")
        for item, row in zip(normalized, eligible, strict=True):
            item["date"] = datetime.fromtimestamp(row["date"], timezone.utc)
        return normalized

    async def collect_data(self, source: Source, content_type: str = "posts") -> list[dict]:
        """
        Resolve the tenant's VK token and the source's external_id, then
        delegate to the shared collector.

        Collection layer is chosen per source via `Source.params["mode"]`:
        - `api` (L1): service token only.
        - `user` (L2): user token only.
        - `auto` (default): try L1 (service token) first; if VK answers with a
          layer-1 error (codes 15/5) the request is retried with the L2 (user)
          token when one is configured. A screen_name is resolved once per run
          and kept for both attempts.

        If no layer produces items and the L1 error is not recoverable, the L1
        error is re-raised so the caller can record the source as failed rather
        than silently returning an empty result.
        """
        from app.services.social.vk_task_access import selected_task_access

        if getattr(source, "source_type", None) in (SourceType.CHAT, SourceType.BROADCAST):
            raise PermissionError("vk_history_consent_required")
        bound = selected_task_access()
        self._public_owners = None
        self.public_coverage_limited = False
        if bound is not None:
            # The request boundary resolves the pinned credential afresh. Skip
            # legacy L1/L2 retries, including implicit owner/newest-row selection.
            self._access_token = "selected-connection"
            self._profile_names = {}
            self._group_names = {}
            owner_ids = (source.params or {}).get("owner_ids")
            self._owner_ids_filter = (
                {str(value) for value in owner_ids} if isinstance(owner_ids, list) and owner_ids else None
            )
            try:
                self._resolved_external_id = (
                    source.external_id
                    if source.source_type == SourceType.SEARCH
                    else await self._resolve_external_id(source.external_id)
                )
                if bound.public_only and bound.selection.mode == self.MODE_USER:
                    self._public_owners = set()
                    if source.source_type != SourceType.SEARCH:
                        owner = int(self._resolved_external_id)
                        if not await self._public_wall(owner):
                            raise VKSelectedRequestError("vk_public_wall_unavailable")
                        self._public_owners.add(owner)
                if getattr(source, "search_bounds", None):
                    return await self._scheduled_posts(source, self._get_api_method(source.source_type, content_type))
                return await super().collect_data(source, content_type)
            finally:
                self._access_token = None
        mode = (source.params or {}).get("mode", self.MODE_AUTO)
        if mode not in (self.MODE_API, self.MODE_USER, self.MODE_AUTO):
            logger.warning(f"Unknown VK mode {mode!r} for source {source.id} - treating as {self.MODE_AUTO}")

        # A search source carries its phrase and filters in params, not a wall.
        # Extended maps and the owner filter are per-run state, so a previous
        # source's response can never leak into this one.
        self._profile_names = {}
        self._group_names = {}
        owner_ids = (source.params or {}).get("owner_ids")
        self._owner_ids_filter = (
            {str(value) for value in owner_ids} if isinstance(owner_ids, list) and owner_ids else None
        )

        # Which web user's L2 (user) token this source collects with.
        # `resolve_source_owner` honours an explicit `Source.params["token_owner"]`
        # (validated as a member of this workspace) and otherwise defaults to the
        # workspace owner; None falls back to the environment (L1 service token).
        self._token_owner = None
        if mode in (self.MODE_USER, self.MODE_AUTO):
            self._token_owner = await resolve_source_owner(source)

        self._resolved_external_id = (
            source.external_id
            if getattr(source, "source_type", None) == SourceType.SEARCH
            else await self._resolve_external_id(source.external_id)
        )

        if mode == self.MODE_USER:
            return await self._collect_with_kinds(source, content_type, ("user_token",))

        l1_token = await resolve_token("vk", kinds=("service_token",))
        if not l1_token:
            if mode == self.MODE_API:
                logger.error(f"No VK service credential available for source {source.id} - collection skipped")
                return []
            # auto: no service token, fall straight to L2
            return await self._collect_with_kinds(source, content_type, ("user_token",))

        self._access_token = l1_token
        self.narrowed_by = None
        try:
            logger.info(f"VK credential ready for source {source.id} (L1 service token)")
            return await super().collect_data(source, content_type)
        except RuntimeError as e:
            if mode == self.MODE_API or not self._is_layer1_unavailable(e):
                raise
            logger.info(f"VK L1 failed for source {source.id}: {e}; retrying with L2 (user token)")
            try:
                items = await self._collect_with_kinds(source, content_type, ("user_token",))
            except AuthorizationRequired as auth_error:
                # Both layers are unusable: L1 cannot see this source *and* nobody
                # has authorised L2. The owner's rule is that an unauthorised
                # source still collects — narrowly, through L1 — so the run
                # reports the *narrow* result plus the reason and the fix, rather
                # than failing the source outright. `narrowed_by` carries the
                # actionable part; the raised error keeps the machine code.
                logger.info("VK source %s collected on L1 only: L2 unavailable (%s)", source.id, auth_error.platform)
                self.narrowed_by = NarrowedAccess(
                    platform=auth_error.platform or "vk",
                    hint=auth_error.hint or "Подключите ВКонтакте, чтобы видеть закрытые сообщества и личные стены.",
                    reason=str(e),
                )
                return []
            if items:
                return items
            # L2 yielded nothing (e.g. no user token configured) - surface the
            # real L1 error rather than pretending the source is empty.
            raise

    async def _collect_with_kinds(self, source: Source, content_type: str, kinds: tuple[str, ...]) -> list[dict]:
        """Run the shared collector with a specific token kind (L1/L2).

        An L2 (user) token can go stale *before* it expires when the deployment's
        IP changes: VK ID binds the access token to the IP it was issued on, so a
        run from another address gets error 5 "another ip address" even though
        the token is far from its expiry. Without a retry the source fails until
        the next hourly renewal. So on a code-5 (IP binding) rejection of a user
        token we force a refresh and retry exactly once — the new token is bound
        to the current IP, which is what the failing request was missing.
        """
        token = await resolve_token("vk", kinds=kinds, owner_user_id=self._token_owner)
        if not token:
            if kinds == ("user_token",):
                # L2 was requested and there is nobody authorized to provide it.
                # Returning [] here made the source look "collected, just empty",
                # so a misconfigured owner stayed invisible; this is the one case
                # where the operator must be told rather than the run.
                raise AuthorizationRequired(
                    f"Нужен личный токен ВКонтакте для источника {source.name}",
                    platform="vk",
                    hint="Подключите ВКонтакте в настройках, чтобы сбор через личный аккаунт заработал.",
                )
            logger.error(f"No VK service credential available for source {source.id} - collection skipped")
            return []
        self._access_token = token
        logger.info(f"VK credential ready for source {source.id} (L2 user token)")
        try:
            return await super().collect_data(source, content_type)
        except RuntimeError as e:
            if kinds != ("user_token",) or not self._is_ip_binding_error(e) or self._token_owner is None:
                raise
            # The user token is bound to a foreign IP. Renew it (which binds it to
            # the IP this request actually runs from) and retry once.
            logger.info(f"VK L2 token rejected for source {source.id} ({e}); refreshing and retrying once")
            from app.services.social.vk_oauth import refresh_user_token

            refreshed = await refresh_user_token(self._token_owner)
            if not refreshed:
                raise
            self._access_token = refreshed
            return await super().collect_data(source, content_type)

    @staticmethod
    def _is_ip_binding_error(error: RuntimeError) -> bool:
        """True for VK error 5 whose text is the IP-binding rejection.

        Code 5 alone is ambiguous (invalid/expired token also maps to 5), so the
        message is narrowed to the "another ip address" wording — the one case a
        refresh fixes. Anything else is left to fail so a real auth problem is not
        masked by an unnecessary refresh.
        """
        return "given to another ip address" in str(error)

    @staticmethod
    def _is_layer1_unavailable(error: RuntimeError) -> bool:
        """True when the VK error means L1 cannot reach the source (codes 15/5)."""
        msg = str(error)
        for code in VKClient.L1_UNAVAILABLE_CODES:
            if f"({code})" in msg:
                return True
        return False

    def _token(self) -> str | None:
        """Resolved token; falls back to the legacy env key when unresolved."""
        return self._access_token or settings.VK_SERVICE_KEY

    def _get_api_method(self, source_type: SourceType, content_type: str) -> str:
        """
        Get VK API method based on source type and content type.

        Args:
                        source_type: Type of source (USER, GROUP, CHANNEL, PUBLIC, etc.)
                        content_type: Type of content to collect (posts, comments, photos, etc.)

        Returns:
                        VK API method name
        """
        if source_type in (SourceType.CHAT, SourceType.BROADCAST):
            raise PermissionError("vk_history_consent_required")
        # Group-like methods (same API for all community types)
        group_methods = {
            "posts": "wall.get",
            "comments": "wall.getComments",
            "info": "groups.getById",
        }

        # A SEARCH source is a phrase, not a wall: VK's global post search.
        search_methods = {
            "posts": "newsfeed.search",
            "comments": "newsfeed.search",
        }

        # User-like methods
        user_methods = {
            "posts": "wall.get",
            "comments": "wall.getComments",
            "info": "users.get",
        }

        # Map SourceType to appropriate method groups
        methods = {
            # User types
            SourceType.USER: user_methods,
            SourceType.BOT: user_methods,
            # Group types (VK communities)
            SourceType.GROUP: group_methods,
            SourceType.CHANNEL: group_methods,
            SourceType.PUBLIC: group_methods,
            SourceType.PAGE: group_methods,
            SourceType.EVENT: group_methods,
            SourceType.SUPERGROUP: group_methods,
            # A global query: newsfeed.search (posts only).
            SourceType.SEARCH: search_methods,
            # Specialized types
            SourceType.MARKET: {
                "posts": "wall.get",
                "comments": "wall.getComments",
                "info": "groups.getById",
                "products": "market.get",
                "product_info": "market.getById",
            },
            SourceType.ALBUM: {
                "photos": "photos.get",
                "info": "photos.getAlbums",
            },
        }

        # Get method group for the source type
        method_group = methods.get(source_type, {})

        # Return specific method or default to wall.get
        return method_group.get(content_type, "wall.get")

    async def _resolve_external_id(self, external_id: str) -> str:
        """
        Convert screen_name to numeric ID if needed.

        Args:
                        external_id: Either numeric ID or screen_name

        Returns:
                        str: Numeric ID (with minus for groups)
        """
        # If already numeric (or negative for groups)
        if external_id.lstrip("-").isdigit():
            return external_id

        from app.services.social.vk_task_access import selected_task_access

        if selected_task_access() is not None:
            match = await self.resolve_user(external_id) or await self.resolve_group(external_id)
            return str(match["id"]) if match else external_id

        # Resolve screen_name via VK API. A nick is tried as a person first
        # (`users.get`), then as a community: `utils.resolveScreenName` answers
        # error 1051 ("method is not available for this profile type") for a
        # service key, yet `users.get` still maps the same nick to its id.
        logger.info(f"Resolving screen_name: {external_id}")
        api_base = require_platform_param(self.platform, "api_base_url", default_kind="vk")
        api_version = require_platform_param(self.platform, "api_version", default_kind="vk")
        auth = {"access_token": self._token(), "v": api_version}

        import httpx

        async with httpx.AsyncClient() as client:
            user_id = await self._resolve_user_id(client, api_base, auth, external_id)
            if user_id is not None:
                logger.info(f"Resolved {external_id} → {user_id} (type: user)")
                return user_id

            # A community nick. `utils.resolveScreenName` answers error 1051 for
            # this app profile type, while `groups.getById` resolves the same
            # screen name and is allowed — so the community is tried first and
            # the generic resolver stays only as a last resort.
            try:
                group_response = await client.get(
                    f"{api_base}/groups.getById", params={"group_id": external_id, **auth}
                )
                group_data = group_response.json()
                groups = group_data.get("response", {}).get("groups") if isinstance(group_data, dict) else None
                group = groups[0] if isinstance(groups, list) and groups else None
                if isinstance(group, dict) and group.get("id"):
                    resolved_id = f"-{group['id']}"
                    logger.info(f"Resolved {external_id} → {resolved_id} (type: {group.get('type') or 'group'})")
                    return resolved_id
            except Exception:  # noqa: BLE001 — resolution is best-effort; collection decides
                logger.debug("VK groups.getById probe failed for %s", external_id, exc_info=True)

            response = await client.get(
                f"{api_base}/utils.resolveScreenName", params={"screen_name": external_id, **auth}
            )
            data = response.json()

            if "response" in data and data["response"]:
                object_id = data["response"]["object_id"]
                object_type = data["response"]["type"]

                # For groups/pages/events, add minus prefix
                if object_type in ["group", "page", "event"]:
                    resolved_id = f"-{object_id}"
                else:
                    resolved_id = str(object_id)

                logger.info(f"Resolved {external_id} → {resolved_id} (type: {object_type})")
                return resolved_id

            logger.warning(f"Cannot resolve screen_name: {external_id}, using as-is")
            return external_id

    async def _resolve_user_id(self, client: Any, api_base: str, auth: dict, screen_name: str) -> str | None:
        """Numeric id of the person with this nick, or None when it is not a person.

        `users.get` accepts a screen_name in `user_ids` and returns an empty list
        for a community nick — that empty answer is how "not a person" is told
        apart from "the call failed". A failed call returns None too and lets the
        next resolution step decide; nothing here turns a transport error into a
        wrong id.
        """
        try:
            response = await client.get(f"{api_base}/users.get", params={"user_ids": screen_name, **auth})
            data = response.json()
        except Exception:  # noqa: BLE001 — resolution is best-effort; collection decides
            logger.debug("VK users.get probe failed for %s", screen_name, exc_info=True)
            return None
        rows = data.get("response") if isinstance(data, dict) else None
        if isinstance(rows, list) and rows:
            row = rows[0]
            user_id = row.get("id") if isinstance(row, dict) else None
            if user_id:
                return str(user_id)
        return None

    def _build_params(self, source: Source, method: str) -> dict:
        """
        Build VK API request parameters.

        Constructs parameters according to VK API requirements:
        - owner_id: User ID (positive) or Group ID (negative)
        - domain: Short name of user/group
        - count: Amount posts (max 100)
        - offset: Pagination offset
        - extended: Include additional fields (0 or 1)
        - filter: Type of posts (all, owner, others, suggests)

        Args:
                        source: Source object with external_id and params
                        method: VK API method name

        Returns:
                        Dictionary with request parameters
        """
        source_params = source.params.get("collection", {}) if source.params else {}
        force_refresh = source.params.get("force_refresh", False)
        cli_dates = source.params.get("cli_dates", {}) if source.params else {}

        # Base parameters for all requests
        base_params = {
            "access_token": self._token(),
            "v": require_platform_param(self.platform, "api_version", default_kind="vk"),  # Configurable API version
        }

        # UNIFIED DATE RANGE LOGIC FOR ALL METHODS
        # Priority 1: force_refresh with start_date - override last_checked
        if force_refresh and cli_dates.get("start_date"):
            logger.info("Force refresh with start_date - overriding last_checked")
            date_from = cli_dates.get("start_date")
            date_to = cli_dates.get("end_date")

        # Priority 2: incremental collection - use max(start_date, last_checked)
        elif source.last_checked:
            start_dt = universal_date_parser(cli_dates.get("start_date")) if cli_dates.get("start_date") else None
            checked_dt = universal_date_parser(source.last_checked)
            if start_dt is not None and checked_dt is not None and start_dt > checked_dt:
                logger.info("Incremental mode - using cli start_date newer than last_checked")
                date_from = start_dt
            else:
                logger.info(f"Incremental mode - using last_checked: {source.last_checked}")
                date_from = source.last_checked
            date_to = cli_dates.get("end_date")  # Can use CLI end_date in incremental mode

        # Priority 3: first collection or no last_checked - use CLI dates if available
        else:
            date_from = cli_dates.get("start_date")
            date_to = cli_dates.get("end_date")
            if date_from:
                logger.info(f"First collection with CLI dates: {date_from} to {date_to}")
            else:
                logger.info("First collection - no date filters applied")

        # Method-specific parameters
        if method in ("wall.get", "wall.getComments"):
            # Parse owner_id from external_id
            owner_id = self._parse_owner_id(source.external_id, source.source_type)

            params_dict = {
                "owner_id": owner_id,
                "count": source_params.get("count", 50),  # Max 100 posts
                "offset": source_params.get("offset", 0),
                "extended": source_params.get("extended", 1),  # Include additional fields
                "filter": source_params.get("filter", "all"),  # all, owner, others, suggests
            }

            # Apply date filters for wall methods (support start_time/end_time)
            if date_from:
                date_from_dt = universal_date_parser(date_from)
                start_time = to_unix_timestamp(date_from_dt)
                if start_time:
                    params_dict["start_time"] = start_time
                    logger.info(f"Applied start_time: {date_from} -> {start_time}")

            if date_to:
                date_to_dt = universal_date_parser(date_to)
                end_time = to_unix_timestamp(date_to_dt)
                if end_time:
                    params_dict["end_time"] = end_time
                    logger.info(f"Applied end_time: {date_to} -> {end_time}")

            base_params.update(params_dict)

        elif method == "newsfeed.search":
            # Global post search. `q` is the phrase; `owner_ids` is applied
            # client-side in `_normalize_response` because the method has no
            # owner parameter. Date bounds come from the same window as wall.get.
            query = (source.external_id or "").strip()
            source_params_full = (source.params or {}).get("collection", {}) if source.params else {}
            params_dict = {
                "q": (source.params or {}).get("query") or query,
                "count": source_params_full.get("count", source_params.get("count", 50)),
                "offset": source_params_full.get("offset", source_params.get("offset", 0)),
                "extended": 1,
                "fields": "screen_name,is_closed,type,members_count",
            }
            if date_from:
                date_from_dt = universal_date_parser(date_from)
                start_time = to_unix_timestamp(date_from_dt)
                if start_time:
                    params_dict["start_time"] = start_time
            if date_to:
                date_to_dt = universal_date_parser(date_to)
                end_time = to_unix_timestamp(date_to_dt)
                if end_time:
                    params_dict["end_time"] = end_time
            base_params.update(params_dict)

        elif method == "users.get":
            # User info request - typically doesn't need date filters
            user_ids = self._parse_owner_id(source.external_id, SourceType.USER)
            base_params.update(
                {
                    "user_ids": abs(int(user_ids)),
                    "fields": "photo_max,city,verified,followers_count",
                }
            )

        elif method == "groups.getById":
            # Group info request - typically doesn't need date filters
            group_id = abs(int(self._parse_owner_id(source.external_id, SourceType.GROUP)))
            base_params.update(
                {
                    "group_id": group_id,
                    "fields": "description,members_count,activity,verified",
                }
            )

        elif method == "market.get":
            # Market products request
            owner_id = self._parse_owner_id(source.external_id, source.source_type)
            params_dict = {
                "owner_id": owner_id,
                "count": source_params.get("count", 50),
                "offset": source_params.get("offset", 0),
                "extended": source_params.get("extended", 1),
            }

            # Market methods might need date filters - add if VK API supports
            # Note: VK Market API may have different date parameters
            if date_from:
                logger.debug("Date filters not implemented for market.get method")

            base_params.update(params_dict)

        elif method == "photos.get":
            # Album photos request
            owner_id = self._parse_owner_id(source.external_id, source.source_type)
            params_dict = {
                "owner_id": owner_id,
                "album_id": source_params.get("album_id", "wall"),
                "count": source_params.get("count", 50),
                "offset": source_params.get("offset", 0),
                "extended": source_params.get("extended", 1),
            }

            # Photos methods might need date filters
            if date_from:
                logger.debug("Date filters not implemented for photos.get method")

            base_params.update(params_dict)

        # Log final parameters for debugging
        if date_from or date_to:
            logger.info(f"Final date range: {date_from} to {date_to}")
        else:
            logger.info("No date filters applied - collecting all available data")

        # Merge with any custom source parameters
        return {**base_params, **source_params}

    def _extract_items_from_response(self, response: dict) -> list:
        """Extract items from VK API response.

        `newsfeed.search` with `extended=1` returns `profiles` and `groups`
        beside `items`; the authors are resolved from those maps later, when the
        aggregated batch is normalised, so the names are kept on the client.
        """
        data = response.get("response") if isinstance(response, dict) else None
        if not isinstance(data, dict):
            return []
        from app.services.social.vk_task_access import selected_task_access

        bound = selected_task_access()
        if self._public_owners is not None and bound is not None and self._resolved_external_id == "search":
            self._public_owners.update(
                row["id"]
                for row in data.get("profiles") or []
                if isinstance(row, dict) and type(row.get("id")) is int and row.get("is_closed") is False
            )
            self._public_owners.update(
                -row["id"]
                for row in data.get("groups") or []
                if isinstance(row, dict) and type(row.get("id")) is int and row.get("is_closed") == 0
            )
        for profile in data.get("profiles") or []:
            if isinstance(profile, dict) and profile.get("id") is not None:
                name = " ".join(part for part in (profile.get("first_name"), profile.get("last_name")) if part)
                if name:
                    self._profile_names = {**(self._profile_names or {}), int(profile["id"]): name}
        for group in data.get("groups") or []:
            if isinstance(group, dict) and group.get("id") is not None and group.get("name"):
                self._group_names = {**(self._group_names or {}), -int(group["id"]): group["name"]}
        return data.get("items", [])

    def _should_stop_pagination(self, response: dict, items: list, page_size: int, total_collected: int) -> bool:
        """Determine if VK pagination should stop.

        `wall.get` reports the wall size as `count`; `newsfeed.search` reports
        the returned page as `count` and the whole result set as `total_count`,
        so the latter wins when present. VK only serves the first 1000 search
        results by `offset`, which is the same ceiling our collection limit
        enforces.
        """
        if not items:
            return True

        data = response.get("response", {}) if isinstance(response, dict) else {}
        total_count = data.get("total_count")
        if total_count is None:
            total_count = data.get("count", 0)
        return len(items) < page_size or total_collected >= total_count or total_collected >= 1000

    def _build_paginated_response(self, all_items: list) -> dict:
        """Build VK response structure for normalization"""
        return {"response": {"items": all_items}}

    def _parse_owner_id(self, external_id: str, source_type: SourceType) -> str:
        """
        Parse VK owner_id from external_id.

        VK uses:
        - Positive IDs for users (e.g., "12345" or "id12345")
        - Negative IDs for groups (e.g., "-12345" or "club12345")

        Args:
                        external_id: An external identifier from Source
                        source_type: Type of source as SourceType enum

        Returns:
                        Formatted owner_id as string
        """
        # Clean up common prefixes
        clean_id = external_id.strip()
        clean_id = clean_id.replace("id", "").replace("club", "").replace("public", "").replace("event", "")
        clean_id = clean_id.replace("-", "")

        # Ensure numeric
        try:
            numeric_id = int(clean_id)
        except ValueError:
            # A non-numeric screen_name. If we already resolved it to a numeric
            # ID for this run, recurse with the resolved value; otherwise fall
            # back to returning the raw screen_name (the API will reject it).
            resolved = self._resolved_external_id or external_id
            if resolved != external_id and resolved.lstrip("-").isdigit():
                # The expected path, not a fault: the nick was mapped to its id.
                logger.debug(f"Owner id: screen_name {external_id} → {resolved}")
                return self._parse_owner_id(resolved, source_type)
            logger.warning(f"Cannot determine VK owner id for {external_id}, using as-is")
            return external_id

        # Apply negative for all community types
        # VK treats all community types as groups (negative IDs)
        community_types = (
            SourceType.GROUP,
            SourceType.CHANNEL,
            SourceType.PUBLIC,
            SourceType.PAGE,
            SourceType.EVENT,
            SourceType.MARKET,
            SourceType.SUPERGROUP,
            SourceType.BROADCAST,
        )

        # User types get positive IDs
        user_types = (SourceType.USER, SourceType.BOT)

        if source_type in community_types:
            return str(-abs(numeric_id))
        elif source_type in user_types:
            return str(abs(numeric_id))
        else:
            # Default to positive ID for unknown types
            logger.warning(f"Unknown source type {source_type}, using positive ID")
            return str(abs(numeric_id))

    @staticmethod
    def _normalize_direct_attachments(attachments: Any) -> list[dict] | None:
        """Snapshot direct photo, video and audio attachments with a playable URL.

        Photos: choose the largest valid size by pixel area (first input wins
        ties). Missing dimensions rank below positive integer dimensions.

        Video: VK does not serve a media file for a wall video, so the snapshot
        keeps the player page under `page` and the poster frame under `poster`;
        `url` stays `None` because a page and a still image are not media files.
        A video without integer ids keeps no page; its poster is still taken
        from the image list when it has a usable size.

        Audio: `audio` and `audio_message` keep their direct `url` when VK
        returns one, and their page under `page` when the ids resolve. Audio is
        displayed but never sent to a media stage.

        Rejected or unavailable media remains a placeholder under the shared
        staging policy. No downloads, repost traversal, token lookup or provider
        calls occur here.
        """
        from app.utils.content_attachments import normalize_attachments

        if type(attachments) is not list:
            return None
        snapshots = []
        for attachment in attachments:
            if type(attachment) is not dict:
                snapshots.append({"type": "unknown", "url": None})
                continue
            media_type = attachment.get("type")
            url = None
            poster = None
            page = None
            if media_type == "photo":
                photo = attachment.get("photo")
                sizes = photo.get("sizes") if type(photo) is dict else None
                best_area = -1
                for size in sizes if type(sizes) is list else []:
                    if type(size) is not dict:
                        continue
                    ref = normalize_attachments([{"type": "photo", "url": size.get("url")}])[0]["url"]
                    if ref is None:
                        continue
                    width, height = size.get("width"), size.get("height")
                    area = (
                        width * height if type(width) is int and type(height) is int and width > 0 and height > 0 else 0
                    )
                    if area > best_area:
                        url, best_area = ref, area
            elif media_type == "video":
                video = attachment.get("video")
                if type(video) is dict:
                    owner_id = video.get("owner_id")
                    video_id = video.get("id")
                    if type(owner_id) is int and type(video_id) is int:
                        page = f"https://vk.com/video{owner_id}_{video_id}"
                    poster = VKClient._video_poster(video)
            elif media_type in ("audio", "audio_message"):
                audio = attachment.get(media_type)
                if type(audio) is dict:
                    url = normalize_attachments([{"type": "audio", "url": audio.get("url")}])[0]["url"]
                    owner_id = audio.get("owner_id")
                    audio_id = audio.get("id")
                    if type(owner_id) is int and type(audio_id) is int:
                        page = f"https://vk.com/audio{owner_id}_{audio_id}"
            snapshot = {"type": media_type, "url": url}
            if poster:
                snapshot["poster"] = poster
            if page:
                snapshot["page"] = page
            snapshots.append(snapshot)
        return normalize_attachments(snapshots)

    @staticmethod
    def _video_poster(video: dict) -> str | None:
        """The video's still frame, kept apart from the playable URL."""
        from app.utils.content_attachments import normalize_attachments

        images = video.get("image")
        if type(images) is not list:
            return None
        best_url, best_area = None, -1
        for image in images:
            if type(image) is not dict:
                continue
            ref = normalize_attachments([{"type": "photo", "url": image.get("url")}])[0]["url"]
            if ref is None:
                continue
            width, height = image.get("width"), image.get("height")
            area = width * height if type(width) is int and type(height) is int and width > 0 and height > 0 else 0
            if area > best_area:
                best_url, best_area = ref, area
        return best_url

    def _normalize_response(self, raw_data: dict, source_type: SourceType) -> list[dict[str, Any]]:
        """
        Normalize VK API response to unified format.

        Converts VK-specific fields to common format:
        — ID: Post/comment ID
        — text: Post text content
        — date: Publication datetime
        — reactions: Combined engagement metrics
        — comments: Comment count
        — shares: Repost count
        — views: View count

        Args:
                                        raw_data: Raw response from VK API
                                        source_type: Type of source

        Returns:
                                        List of normalized content items
        """
        # Handle VK API response format
        if "response" not in raw_data:
            logger.warning(f"Unexpected VK response format: {raw_data}")
            return []

        response = raw_data["response"]
        items = response.get("items", [])

        if not items:
            logger.info("No items in VK response")
            return []

        normalized = []
        for item in items:
            try:
                if self._public_owners is not None and (
                    item.get("owner_id") not in self._public_owners or item.get("friends_only")
                ):
                    self.public_coverage_limited = True
                    continue
                # A search source may be narrowed to specific communities:
                # `newsfeed.search` has no owner parameter, so the wall is
                # filtered here instead of pretending the API did it.
                if self._owner_ids_filter is not None and str(item.get("owner_id")) not in self._owner_ids_filter:
                    continue
                # Extract engagement metrics
                likes = item.get("likes", {}).get("count", 0)
                comments = item.get("comments", {}).get("count", 0)
                reposts = item.get("reposts", {}).get("count", 0)
                views = item.get("views", {}).get("count", 0)

                # The author of the item, in the shape task selection reads.
                # `from_id` is who wrote it; on a community wall it is the group
                # itself (negative). A missing id leaves the author out rather
                # than guessing one.
                owner_id = item.get("owner_id")
                post_id = item.get("id")
                author_id = item.get("from_id") if item.get("from_id") is not None else owner_id
                author = None
                if author_id is not None:
                    author = {"platform": "vk", "external_id": str(author_id), "id": author_id}
                    name = (
                        (self._group_names or {}).get(author_id)
                        if author_id < 0
                        else (self._profile_names or {}).get(author_id)
                    )
                    if name:
                        author["name"] = name

                # Build normalized item
                normalized_item = {
                    "id": str(item.get("id", "")),
                    "external_id": f"{item.get('owner_id', '')}_{item.get('id', '')}",
                    "text": item.get("text", ""),
                    "date": datetime.fromtimestamp(item.get("date", 0)),
                    # Engagement metrics
                    "likes": likes,
                    "comments": comments,
                    "shares": reposts,
                    "views": views,
                    "reactions": likes + comments + reposts,  # Combined metric
                    "metric_availability": {
                        "reactions": all(
                            isinstance(item.get(k), dict) and item[k].get("count") is not None
                            for k in ("likes", "comments", "reposts")
                        ),
                        "comments": isinstance(item.get("comments"), dict)
                        and item["comments"].get("count") is not None,
                        "views": isinstance(item.get("views"), dict) and item["views"].get("count") is not None,
                    },
                    # Metadata
                    "source_type": get_enum_value(source_type),
                    "platform": "vkontakte",
                    "post_type": item.get("post_type", "post"),
                    # Additional VK-specific fields
                    "from_id": item.get("from_id"),
                    "owner_id": item.get("owner_id"),
                    "author": author,
                    "permalink": (
                        f"https://vk.com/wall{owner_id}_{post_id}"
                        if owner_id is not None and post_id is not None
                        else None
                    ),
                    "is_pinned": item.get("is_pinned", False),
                    "marked_as_ads": item.get("marked_as_ads", False),
                }

                # Include attachments info if present
                if "attachments" in item:
                    raw_attachments = item["attachments"]
                    attachment_types = (
                        [att.get("type") if type(att) is dict else None for att in raw_attachments]
                        if type(raw_attachments) is list
                        else []
                    )
                    normalized_item["has_attachments"] = True
                    normalized_item["attachment_types"] = attachment_types
                    snapshots = self._normalize_direct_attachments(raw_attachments)
                    if snapshots is not None:
                        normalized_item["attachments"] = snapshots

                normalized.append(normalized_item)

            except Exception as e:
                logger.error(f"Error normalizing VK item: {e}", exc_info=True)
                continue

        logger.info(f"Normalized {len(normalized)} VK items from {len(items)} raw items")
        return normalized

    async def _search_token(
        self, owner_user_id: int | None, *, require_user: bool = True, kinds: tuple[str, ...] | None = None
    ) -> str:
        """Token for a search method, with a user-facing error when missing.

        `groups.search` and `users.search` only accept a user token; a
        deployment with just `VK_SERVICE_KEY` can still run `newsfeed.search`.
        `database.getCities` is the opposite case: a user token answers error
        1051, so its caller asks for the service key first.
        """
        from app.services.social.vk_task_access import selected_task_access

        if selected_task_access() is not None:
            return "selected-connection"
        wanted = kinds or (("user_token",) if require_user else ("user_token", "service_token"))
        token = await resolve_token("vk", kinds=wanted, owner_user_id=owner_user_id)
        if not token:
            raise AuthorizationRequired(
                "Для поиска по ВКонтакте нужен личный токен",
                platform="vk",
                hint="Подключите ВКонтакте в настройках — поиск сообществ и людей работает от имени аккаунта.",
            )
        return token

    async def _search_response(
        self,
        method: str,
        params: dict,
        owner_user_id: int | None,
        *,
        require_user: bool = True,
        kinds: tuple[str, ...] | None = None,
    ) -> dict:
        from app.services.social.vk_task_access import selected_task_access

        token = await self._search_token(owner_user_id, require_user=require_user, kinds=kinds)
        payload = {
            **params,
            "access_token": token,
            "v": require_platform_param(self.platform, "api_version", default_kind="vk"),
        }
        response = await self._fetch_page(method, payload)
        # A short-lived VK ID token expires mid-flight; renew it once instead of
        # asking the operator to reconnect every hour.
        error = response.get("error") if isinstance(response, dict) else None
        code = error.get("error_code") if isinstance(error, dict) else None
        if code == 5 and owner_user_id is not None and selected_task_access() is None:
            from app.services.social.vk_oauth import refresh_user_token

            refreshed = await refresh_user_token(owner_user_id)
            if refreshed:
                payload["access_token"] = refreshed
                response = await self._fetch_page(method, payload)
        return response.get("response") if isinstance(response, dict) else {}

    async def search_groups(
        self,
        query: str,
        *,
        owner_user_id: int | None = None,
        group_type: str | None = None,
        city_id: int | None = None,
        country_id: int | None = None,
        sort: int = 0,
        offset: int = 0,
        count: int = 20,
    ) -> list[dict]:
        """`groups.search`: communities matching a substring, like vk.ru search."""
        params: dict[str, Any] = {"q": query, "sort": sort, "offset": offset, "count": max(1, min(count, 1000))}
        if group_type in ("group", "page", "event"):
            params["type"] = group_type
        if city_id:
            params["city_id"] = city_id
        elif country_id:
            params["country_id"] = country_id
        data = await self._search_response("groups.search", params, owner_user_id)
        return [
            {
                "platform": "vk",
                "source_type": "group",
                "external_id": str(-abs(int(group["id"]))),
                "name": group.get("name"),
                "screen_name": group.get("screen_name"),
                "members_count": group.get("members_count"),
                "is_closed": group.get("is_closed"),
                "type": group.get("type"),
            }
            for group in data.get("items") or []
            if isinstance(group, dict) and group.get("id") is not None
        ]

    async def search_users(
        self,
        query: str,
        *,
        owner_user_id: int | None = None,
        city_id: int | None = None,
        country_id: int | None = None,
        offset: int = 0,
        count: int = 20,
    ) -> list[dict]:
        """`users.search`: people matching a query (city/age filters optional)."""
        params: dict[str, Any] = {
            "q": query,
            "offset": offset,
            "count": max(1, min(count, 1000)),
            "fields": "screen_name,city,verified,followers_count,occupation",
        }
        if city_id:
            params["city"] = city_id
        elif country_id:
            params["country"] = country_id
        data = await self._search_response("users.search", params, owner_user_id)
        return [
            {
                "platform": "vk",
                "source_type": "user",
                "external_id": str(user["id"]),
                "name": " ".join(part for part in (user.get("first_name"), user.get("last_name")) if part) or None,
                "screen_name": user.get("screen_name"),
                "city": (user.get("city") or {}).get("title") if isinstance(user.get("city"), dict) else None,
                "followers_count": user.get("followers_count"),
                "verified": user.get("verified"),
            }
            for user in data.get("items") or []
            if isinstance(user, dict) and user.get("id") is not None
        ]

    async def get_cities(
        self, query: str, *, owner_user_id: int | None = None, country_id: int = 1, count: int = 20
    ) -> list[dict]:
        """`database.getCities`: resolve a city name to the id filters require."""
        params: dict[str, Any] = {"country_id": country_id, "count": max(1, min(count, 1000)), "lang": "ru"}
        if query:
            params["q"] = query
        else:
            params["need_all"] = 0
        data = await self._search_response(
            "database.getCities",
            params,
            owner_user_id,
            kinds=("service_token", "user_token"),
        )
        return [
            {
                "id": city.get("id"),
                "title": city.get("title"),
                "region": city.get("region"),
                "country": city.get("country"),
            }
            for city in data.get("items") or []
            if isinstance(city, dict) and city.get("id") is not None
        ]

    async def _identity_response(self, method: str, params: dict[str, Any]) -> Any:
        """The `response` body of one identity read (users.get / groups.getById).

        Both methods accept the service key and the personal token, so both
        kinds are offered, and the request stays on the shared `_make_request`
        path. A VK "no such object" answer (RESOLVE_NOT_FOUND_CODES) reads as
        an empty dict — the caller decides "not found"; any other API error
        goes through `_raise_api_error`, so an auth or transport error
        propagates instead of reading as a missing entry.
        """
        from app.services.social.vk_task_access import selected_task_access

        token = (
            "selected-connection"
            if selected_task_access() is not None
            else await resolve_token("vk", kinds=("service_token", "user_token"))
        )
        if not token:
            raise AuthorizationRequired(
                "Нужен токен ВКонтакте, чтобы распознать сообщество или человека",
                platform="vk",
                hint="Подключите ВКонтакте в настройках — импорт читает только профиль, ничего не публикует.",
            )
        payload = {
            **params,
            "access_token": token,
            "v": require_platform_param(self.platform, "api_version", default_kind="vk"),
        }
        from app.services.task_search_batches import current_batch

        if batch := current_batch.get():
            await batch.request()
        response = await self._make_request(method, payload)
        if not isinstance(response, dict):
            return {}
        error = response.get("error")
        if isinstance(error, dict):
            if error.get("error_code") in VKClient.RESOLVE_NOT_FOUND_CODES:
                return {}
            self._raise_api_error(response)
            return {}
        return response.get("response")

    async def resolve_group(self, identifier: str) -> dict | None:
        """The community behind a screen name or numeric id, None when absent.

        `groups.getById` answers for both forms (unlike `groups.search`, which
        is refused for this app profile type). Community walls are
        `owner_id=-<id>` in our model, so the id comes back negative.
        """
        data = await self._identity_response("groups.getById", {"group_id": identifier})
        rows = data.get("groups") if isinstance(data, dict) else data
        row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else None
        if row is None or not row.get("id"):
            return None
        is_closed = row.get("is_closed")
        return {
            "id": -int(row["id"]),
            "screen_name": row.get("screen_name"),
            "name": row.get("name"),
            "is_closed": None if is_closed is None else bool(is_closed),
        }

    async def _public_wall(self, owner: int) -> bool:
        """Verify the discovered wall against fresh public identity metadata."""
        if owner < 0:
            group = await self.resolve_group(str(-owner))
            return bool(group and group["id"] == owner and group["is_closed"] is False)
        data = await self._identity_response("users.get", {"user_ids": str(owner)})
        return bool(
            isinstance(data, list)
            and data
            and isinstance(data[0], dict)
            and data[0].get("id") == owner
            and data[0].get("is_closed") is False
            and not data[0].get("deactivated")
        )

    async def resolve_user(self, identifier: str) -> dict | None:
        """The person behind a screen name or numeric id, None when absent.

        `users.get` answers "no such person" with an empty list (also for a
        community nick), not with an error — that empty answer is the None case.
        """
        # `screen_name` is asked for explicitly: without it the answer carries
        # only the numeric id, and an existing source that stores the nick
        # (a legacy row) can no longer be recognised as the same person.
        data = await self._identity_response("users.get", {"user_ids": identifier, "fields": "screen_name"})
        rows = data if isinstance(data, list) else []
        row = rows[0] if rows and isinstance(rows[0], dict) else None
        if row is None or not row.get("id"):
            return None
        name = " ".join(part for part in (row.get("first_name"), row.get("last_name")) if part)
        return {
            "id": int(row["id"]),
            "screen_name": row.get("screen_name"),
            "name": name or None,
        }

    async def post_comment(
        self,
        owner_id: int,
        post_id: int,
        message: str,
        dry_run: bool = True,
    ) -> dict:
        """Post a comment to a VK wall post.

        Args:
                        owner_id: Owner ID of the post (negative for groups)
                        post_id: Post ID
                        message: Comment text
                        dry_run: If True, return payload without posting (default True)

        Returns:
                        Dict with 'success', 'payload', and optionally 'comment_id'
        """
        payload = {
            "owner_id": owner_id,
            "post_id": post_id,
            "message": message,
        }

        if dry_run:
            logger.info(f"[DRY RUN] VK post_comment: owner={owner_id}, post={post_id}")
            return {"success": True, "dry_run": True, "payload": payload}

        token = self._access_token or await resolve_token("vk")
        if not token:
            return {"success": False, "error": "No VK token available"}

        api_version = require_platform_param(self.platform, "api_version", default_kind="vk")
        params = {**payload, "access_token": token, "v": api_version}
        result = await self._make_request("wall.createComment", params)

        if "error" in result:
            return {"success": False, "error": result["error"].get("error_msg", "Unknown error")}

        comment_id = result.get("response", {}).get("comment_id")
        return {"success": True, "dry_run": False, "comment_id": comment_id, "payload": payload}
