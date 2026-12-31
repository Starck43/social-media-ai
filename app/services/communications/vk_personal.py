"""Owner consent for one VK account in one workspace. No token copies."""

from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import is_bypass
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.catalog.task_capabilities import connector_product_capabilities
from app.models import Tenant, WorkspaceConnection
from app.models.identity.user_credential import UserCredential
from app.models.managers.unified_message_manager import require_message_permission
from app.models.managers.user_credential_manager import user_credentials
from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize
from app.services.communications.vk_history import VK_HISTORY_METHOD, VKHistoryUnavailable, vk_history_grant
from app.services.communications.vk_transport import fetch_history, probe_history
from app.services.connections.visibility import provider_allowed
from app.services.social.vk_connections import _account_id
from app.services.social.vk_oauth import renew_if_expiring
from app.services.tenancy.entitlements import decide
from app.types import ActionType


async def _access(session, tenant_id, actor_id):
    try:
        if is_bypass() or require_message_permission(ActionType.VIEW) != tenant_id:
            raise ConnectionDenied()
        await _authorize(session, tenant_id, actor_id, write=True)
        if not await provider_allowed(session, actor_id, "vk"):
            raise ConnectionDenied()
    except PermissionError:
        raise VKHistoryUnavailable("vk_history_actor_unavailable") from None
    tenant = await session.get(Tenant, tenant_id, populate_existing=True)
    if not decide(tenant, connector_product_capabilities("vk")).allowed:
        raise VKHistoryUnavailable("vk_history_plan")


def _credentials(row, binding=None):
    if row is None or not isinstance(row.meta, dict) or not row.is_active:
        raise VKHistoryUnavailable("vk_history_reauth")
    meta = row.meta
    account = _account_id(meta)
    if not account or meta.get("refresh_attempt") or meta.get("refresh_failed_at"):
        raise VKHistoryUnavailable("vk_history_reauth")
    # Explicit method restrictions are never upgraded into a correspondence grant.
    if "vk_method_grants" in meta or "vk_method_scopes" in meta:
        raise VKHistoryUnavailable("vk_history_restricted")
    if binding is not None and (
        binding.get("credential_id") != row.id
        or binding.get("account_key") != str(account)
        or not meta.get("history_epoch")
        or binding.get("epoch") != meta["history_epoch"]
    ):
        raise VKHistoryUnavailable("vk_history_grant_unavailable")
    return account


async def _current(session, actor_id, *, lock=False):
    query = (
        select(UserCredential)
        .where(
            UserCredential.user_id == actor_id,
            UserCredential.platform == "vk",
            UserCredential.kind == "user_token",
            UserCredential.is_active.is_(True),
        )
        .limit(2)
    )
    if lock:
        query = query.with_for_update(read=True)
    rows = list(await session.scalars(query.execution_options(populate_existing=True)))
    if len(rows) != 1:
        raise VKHistoryUnavailable("vk_history_reauth")
    return rows[0]


async def _personal(tenant_id, actor_id, binding=None):
    async with async_session_maker() as session:
        await _access(session, tenant_id, actor_id)
        row = await _current(session, actor_id)
        account = _credentials(row, binding)
        credential_id = row.id
        expires = row.expires_at
    if expires is not None and (expires - datetime.now(timezone.utc)).total_seconds() < 60:
        try:
            if not await renew_if_expiring(actor_id):
                raise VKHistoryUnavailable("vk_history_reauth")
        except Exception:
            raise VKHistoryUnavailable("vk_history_reauth") from None
    async with async_session_maker() as session:
        await _access(session, tenant_id, actor_id)
        row = await _current(session, actor_id)
        if (
            row.id != credential_id
            or _credentials(row, binding) != account
            or (row.expires_at and row.expires_at <= datetime.now(timezone.utc))
        ):
            raise VKHistoryUnavailable("vk_history_reauth")
        try:
            return row, row.reveal(), account
        except (RuntimeError, ValueError):
            raise VKHistoryUnavailable("vk_history_reauth") from None


def _connections(tenant_id, actor_id):
    return select(WorkspaceConnection).where(
        WorkspaceConnection.tenant_id == tenant_id,
        WorkspaceConnection.owner_user_id == actor_id,
        WorkspaceConnection.provider_id == "vk",
        WorkspaceConnection.auth_method == VK_HISTORY_METHOD,
    )


def _state(rows):
    return {row.id: (row.updated_at, row.is_active, row.state, vk_history_grant(row)) for row in rows}


async def _recheck(tenant_id, actor_id, credential, expected):
    """No connection locks across HTTP. Revalidate before each private request."""
    async with async_session_maker() as session:
        await _access(session, tenant_id, actor_id)
        current = await _current(session, actor_id)
        if (
            current.id != credential.id
            or _credentials(current) != _credentials(credential)
            or current.updated_at != credential.updated_at
            or (current.expires_at and current.expires_at <= datetime.now(timezone.utc))
        ):
            raise VKHistoryUnavailable("vk_history_reauth")
        if _state(await session.scalars(_connections(tenant_id, actor_id))) != expected:
            raise VKHistoryUnavailable("vk_history_grant_unavailable")


async def enable_history(tenant_id, actor_id):
    async with async_session_maker() as session:
        await _access(session, tenant_id, actor_id)
        previous = _state(await session.scalars(_connections(tenant_id, actor_id)))
    credential, token, account = await _personal(tenant_id, actor_id)

    async def recheck():
        await _recheck(tenant_id, actor_id, credential, previous)

    try:
        await probe_history(token, account, recheck=recheck)
    except VKHistoryUnavailable as exc:
        if str(exc).startswith("vk_history_denied_"):
            async with async_session_maker() as session, session.begin():
                await _access(session, tenant_id, actor_id)
                await _expire(session, tenant_id, actor_id, account, previous)
        raise
    async with user_credentials.locked_vk_token(user_id=actor_id) as (session, row):
        await _access(session, tenant_id, actor_id)
        if (
            row is None
            or row.id != credential.id
            or row.updated_at != credential.updated_at
            or (row.expires_at and row.expires_at <= datetime.now(timezone.utc))
            or _credentials(row) != account
        ):
            raise VKHistoryUnavailable("vk_history_reauth")
        # A local instance may still be on the pre-VK schema.
        checks = await session.scalar(
            text("""SELECT count(*) FROM pg_constraint c
            JOIN pg_class t ON t.oid=c.conrelid JOIN pg_namespace n ON n.oid=t.relnamespace
            WHERE n.nspname=:schema AND t.relname IN ('message_threads','unified_messages','contact_channel_stats')
            AND c.conname='ck_'||t.relname||'_channel' AND pg_get_constraintdef(c.oid) LIKE '%''vk''%'"""),
            {"schema": settings.DB_SCHEMA},
        )
        if checks != 3:
            raise VKHistoryUnavailable("vk_history_schema")
        epoch = row.meta.get("history_epoch") or str(uuid4())
        if not row.meta.get("history_epoch"):
            row.meta = {**row.meta, "history_epoch": epoch}
        connection = None
        connections = list(await session.scalars(_connections(tenant_id, actor_id).with_for_update()))
        if _state(connections) != previous:
            raise VKHistoryUnavailable("vk_history_grant_unavailable")
        for existing in connections:
            if existing.account_key == str(account):
                connection = existing
            else:
                existing.is_active = False
                existing.state = "disabled"
        if connection is None:
            connection = WorkspaceConnection(
                tenant_id=tenant_id,
                owner_user_id=actor_id,
                platform="vk",
                provider_id="vk",
                auth_method=VK_HISTORY_METHOD,
                schema_version=CATALOG_VERSION,
                label="Переписка ВКонтакте",
                account_key=str(account),
            )
            session.add(connection)
        grant = vk_history_grant(connection)
        if (
            not connection.is_active
            or connection.state != "verified"
            or not grant
            or connection.config["vk_history"].get("epoch") != epoch
            or connection.config["vk_history"].get("credential_id") != row.id
        ):
            grant = str(uuid4())
        connection.config = {
            "vk_history": {
                "owner_user_id": actor_id,
                "account_key": str(account),
                "grant_id": grant,
                "credential_id": row.id,
                "epoch": epoch,
            }
        }
        connection.state = "verified"
        connection.is_active = True
        connection.checked_at = datetime.now(timezone.utc)
        await session.flush()
        return connection.id


async def disable_history(tenant_id, actor_id):
    async with async_session_maker() as session, session.begin():
        await _authorize(session, tenant_id, actor_id)
        for connection in await session.scalars(_connections(tenant_id, actor_id).with_for_update()):
            connection.is_active = False
            connection.state = "disabled"


async def read_personal(session, *, tenant_id, actor_id, connection_id, grant_id, start, end, limit):
    connection = await session.scalar(
        _connections(tenant_id, actor_id)
        .where(WorkspaceConnection.id == connection_id)
        .execution_options(populate_existing=True)
    )
    if (
        connection is None
        or not connection.is_active
        or connection.state != "verified"
        or not grant_id
        or vk_history_grant(connection) != grant_id
    ):
        raise VKHistoryUnavailable("vk_history_grant_unavailable")
    binding = connection.config["vk_history"]
    previous = _state(await session.scalars(_connections(tenant_id, actor_id)))
    row, token, account = await _personal(tenant_id, actor_id, binding)

    async def recheck():
        await _recheck(tenant_id, actor_id, row, previous)

    try:
        result = await fetch_history(token, account, start=start, end=end, limit=limit, recheck=recheck)
    except VKHistoryUnavailable as exc:
        if str(exc).startswith("vk_history_denied_"):
            await _expire(session, tenant_id, actor_id, account, previous)
        raise
    await _access(session, tenant_id, actor_id)
    current = await _current(session, actor_id, lock=True)
    if (
        _credentials(current, binding) != account
        or current.updated_at != row.updated_at
        or (current.expires_at and current.expires_at <= datetime.now(timezone.utc))
    ):
        raise VKHistoryUnavailable("vk_history_reauth")
    # ingest_vk_history locks and rechecks the workspace grant before any persistence.
    return result


async def _expire(session, tenant_id, actor_id, account, previous):
    rows = await session.scalars(
        _connections(tenant_id, actor_id)
        .where(WorkspaceConnection.account_key == str(account))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for row in rows:
        if row.is_active and _state([row])[row.id] == previous.get(row.id):
            row.state = "reauth"
            await session.flush()
