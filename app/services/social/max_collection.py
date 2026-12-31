"""Read one explicitly connected MAX chat with its owner's workspace bot."""

from datetime import datetime, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.integrations.catalog import CATALOG_VERSION, MAX
from app.integrations.task_resource_pins import WorkspaceAccountPin
from app.models import Platform, Source, Tenant, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize, _connection
from app.services.connections.visibility import provider_allowed
from app.services.social.base import _end_of_day_if_date_only
from app.services.tenancy.entitlements import decide
from app.services.tenancy.limits import check_source_limit
from app.types import PlatformType, SourceType
from app.utils.crypto import decrypt_secret, encrypt_secret
from app.utils.date_parsing import universal_date_parser


class MaxUnavailable(ValueError):
    def __init__(self):
        super().__init__("max_read_unavailable")


def _client(token):
    if not token or not token.isascii() or not token.isprintable() or len(token) > 2048:
        raise MaxUnavailable()
    return httpx.AsyncClient(
        base_url=MAX.api_base_url, headers={"Authorization": token}, timeout=10, follow_redirects=False, trust_env=False
    )


async def _get(client, path, **params):
    from app.services.task_search_batches import current_batch

    if batch := current_batch.get():
        await batch.request()
    try:
        response = await client.get(path, params=params)
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError):
        raise MaxUnavailable() from None
    if not isinstance(data, dict):
        raise MaxUnavailable()
    return data


async def _identity(client, chat_id):
    me = await _get(client, "/me")
    chat = await _get(client, f"/chats/{chat_id}")
    if (
        me.get("is_bot") is not True
        or type(me.get("user_id")) is not int
        or chat.get("chat_id") != chat_id
        or chat.get("status") != "active"
        or chat.get("type") not in ("chat", "channel")
    ):
        raise MaxUnavailable()
    return me["user_id"], chat


async def _messages(client, chat_id, count, **bounds):
    page = (await _get(client, "/messages", chat_id=chat_id, count=count, **bounds)).get("messages")
    if not isinstance(page, list) or len(page) > count:
        raise MaxUnavailable()
    for message in page:
        if (
            not isinstance(message, dict)
            or not isinstance(message.get("recipient"), dict)
            or message["recipient"].get("chat_id") != chat_id
            or type(message.get("timestamp")) is not int
            or not isinstance(message.get("body"), dict)
            or not isinstance(message["body"].get("mid"), str)
        ):
            raise MaxUnavailable()
    return page


def matches(source, row):
    config = row.config or {}
    return (
        row.provider_id == "max"
        and row.auth_method == "bot_token"
        and row.platform == "max"
        and row.owner_user_id == source.owner_user_id
        and row.tenant_id == source.tenant_id
        and row.id == (source.params or {}).get("max_connection_id")
        and config.get("source_id") == source.id
        and source.source_type in (SourceType.CHANNEL, SourceType.CHAT)
        and type(config.get("chat_id")) is int
        and str(config["chat_id"]) == source.external_id
        and row.account_key == f"{config.get('bot_id')}:{source.external_id}"
    )


async def connection_active(source):
    """Project only the saved state, without a provider call or secret access."""
    from app.core.database import async_session_maker

    connection_id = (source.params or {}).get("max_connection_id")
    if type(connection_id) is not int:
        return False
    async with async_session_maker() as session:
        if not await provider_allowed(session, source.owner_user_id, "max"):
            return False
        row = await session.scalar(
            select(WorkspaceConnection).where(
                WorkspaceConnection.tenant_id == source.tenant_id,
                WorkspaceConnection.owner_user_id == source.owner_user_id,
                WorkspaceConnection.id == connection_id,
                WorkspaceConnection.is_active.is_(True),
                WorkspaceConnection.state == "verified",
                WorkspaceConnection.provider_id == "max",
            )
        )
        return row is not None and matches(source, row)


async def connect(session, tenant_id, actor_id, token, address):
    await _authorize(session, tenant_id, actor_id, write=True, require_source_view=True)
    if not await provider_allowed(session, actor_id, "max"):
        raise ConnectionDenied()
    tenant = await session.get(Tenant, tenant_id)
    if not decide(tenant, ("connector.max.read",)).allowed:
        raise ConnectionDenied()
    if len(address) > 20 or not address.removeprefix("-").isdecimal():
        raise MaxUnavailable()
    chat_id = int(address)
    if not chat_id or not -(2**63) <= chat_id < 2**63:
        raise MaxUnavailable()
    async with _client(token) as client:
        bot_id, chat = await _identity(client, chat_id)
        # Membership alone does not grant history access. Discard the probe immediately.
        await _messages(client, chat_id, 1)
    # Bootstrap installations can have explicit VK/TG IDs ahead of the sequence.
    # Never reactivate a platform disabled by an operator.
    query = select(Platform).where(Platform.platform_type == PlatformType.MAX).with_for_update()
    platform = await session.scalar(query)
    for _ in range(len(PlatformType) + 1):
        if platform is not None:
            break
        await session.execute(
            insert(Platform)
            .values(name="MAX", platform_type=PlatformType.MAX, base_url="https://max.ru", is_active=True)
            .on_conflict_do_nothing()
        )
        platform = await session.scalar(query)
    if not platform or not platform.is_active:
        raise MaxUnavailable()
    source = await session.scalar(
        select(Source)
        .where(Source.tenant_id == tenant_id, Source.platform_id == platform.id, Source.external_id == str(chat_id))
        .with_for_update()
    )
    key = f"{bot_id}:{chat_id}"
    row = await session.scalar(
        select(WorkspaceConnection)
        .where(
            WorkspaceConnection.tenant_id == tenant_id,
            WorkspaceConnection.owner_user_id == actor_id,
            WorkspaceConnection.provider_id == "max",
            WorkspaceConnection.auth_method == "bot_token",
            WorkspaceConnection.account_key == key,
        )
        .with_for_update()
    )
    if source is not None and (not source.is_active or source.lane_private or not row or not matches(source, row)):
        raise ConnectionDenied()
    if source is None and await check_source_limit(tenant, session=session):
        raise ValueError("source_limit")
    title = str(chat.get("title") or f"MAX {chat_id}")[:100]
    if not row:
        row = WorkspaceConnection(
            tenant_id=tenant_id,
            owner_user_id=actor_id,
            platform="max",
            provider_id="max",
            auth_method="bot_token",
            schema_version=CATALOG_VERSION,
            label=title,
            account_key=key,
            config={},
        )
        session.add(row)
        await session.flush()
    if not source:
        source = await Source.objects.create(
            session=session,
            tenant_id=tenant_id,
            owner_user_id=actor_id,
            platform_id=platform.id,
            external_id=str(chat_id),
            name=title,
            is_active=True,
            source_type=SourceType.CHANNEL if chat["type"] == "channel" else SourceType.CHAT,
            params={"mode": "pull", "max_connection_id": row.id},
        )
        await session.flush()
    row.config = {"chat_id": chat_id, "bot_id": bot_id, "source_id": source.id}
    row.is_active = True
    row.state = "verified"
    row.checked_at = datetime.now(timezone.utc)
    secret = await session.get(WorkspaceConnectionSecret, row.id)
    if not secret:
        secret = WorkspaceConnectionSecret(connection_id=row.id)
        session.add(secret)
    secret.secret_encrypted = encrypt_secret(token)
    await session.flush()
    return source


async def reader(session, tenant_id, actor_id, source, pin):
    if not isinstance(pin, WorkspaceAccountPin):
        raise ConnectionDenied()
    row = await _connection(session, tenant_id, actor_id, pin.connection_id)
    if (
        not matches(source, row)
        or row.state != "verified"
        or not row.is_active
        or row.schema_version != CATALOG_VERSION
        or WorkspaceAccountPin.from_connection(row, source_id=source.id) != pin
    ):
        raise ConnectionDenied()
    secret = await session.get(WorkspaceConnectionSecret, row.id, populate_existing=True)
    try:
        token = decrypt_secret(secret.secret_encrypted) if secret else None
    except (RuntimeError, ValueError):
        raise ConnectionDenied() from None
    if not token:
        raise ConnectionDenied()
    return MaxReader(token, row.config["bot_id"], row.config["chat_id"])


class MaxReader:
    public_coverage_limited = False

    def __init__(self, token, bot_id, chat_id):
        self._token = token
        self.bot_id = bot_id
        self.chat_id = chat_id

    async def collect_data(self, source, content_type):
        if content_type != "posts" or str(self.chat_id) != source.external_id:
            raise MaxUnavailable()
        dates = source.params.get("cli_dates") or {}
        start, end = dates.get("start_date"), dates.get("end_date")
        lower = int(universal_date_parser(start).timestamp() * 1000) if start else 0
        upper = (
            int(_end_of_day_if_date_only(end, universal_date_parser(end)).timestamp() * 1000)
            if end
            else int(datetime.now(timezone.utc).timestamp() * 1000)
        )
        page_size = max(1, min(100, settings.SOCIAL_PAGE_SIZE))
        cap = int(source.params["collection"]["limit"] or 100)
        from app.services.task_search_batches import current_batch

        batch = current_batch.get()
        if batch:
            upper = batch.feed.get("upper", upper)
            cap = min(cap, batch.left("saved"))
        items = {}
        async with _client(self._token) as client:
            bot_id, chat = await _identity(client, self.chat_id)
            if bot_id != self.bot_id or chat["type"] != source.source_type.db_value:
                raise MaxUnavailable()
            for _ in range(2 + cap // page_size):
                if batch:
                    page_size = min(page_size, batch.left("scanned"), cap - len(items))
                    if not page_size or not batch.left("requests"):
                        source.search_full = True
                        break
                page = await _messages(client, self.chat_id, page_size, **{"from": upper, "to": lower})
                if batch:
                    batch.take("scanned", len(page))
                for message in page:
                    stamp = message["timestamp"]
                    body = message["body"]
                    if not lower <= stamp <= upper or not body["mid"]:
                        raise MaxUnavailable()
                    if not isinstance(body.get("text"), str) or not body["text"].strip():
                        continue
                    items[body["mid"]] = {
                        "platform": "max",
                        "content_type": "post",
                        "external_id": body["mid"],
                        "text": body["text"],
                        "published_at": datetime.fromtimestamp(stamp / 1000, timezone.utc).isoformat(),
                    }
                if len(page) < page_size or len(items) > cap:
                    self.public_coverage_limited = len(items) > cap
                    break
                # Overlap the oldest millisecond to preserve timestamp ties.
                oldest = min(m["timestamp"] for m in page)
                if oldest >= upper:
                    self.public_coverage_limited = True
                    break
                upper = oldest
                if batch:
                    batch.feed["upper"] = upper
            else:
                self.public_coverage_limited = True
        if getattr(source, "search_bounds", None):
            source.search_full = getattr(source, "search_full", False) or self.public_coverage_limited
            if batch and self.public_coverage_limited:
                batch.reason = "unknown"
        return list(items.values())[:cap]
