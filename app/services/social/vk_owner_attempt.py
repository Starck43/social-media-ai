"""Non-routed PostgreSQL fixture for an authenticated owner's one-use VK attempt.

No OAuth route, exchange, credential reads, provider grant, or SEARCH permit.
The fixture receipt says only that another test principal supplied a marker.
"""

import hashlib
import json
import re
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.permissions import get_current_user
from app.core.tenant_context import current_tenant_id, is_bypass
from app.models import Tenant, TenantUser, User, WorkspaceRole
from app.services.social.platform_config import catalog_platform_config, require_config_param

SCHEMA = "t105_attempt_stage"
DATABASE = "t105_owner_attempts"
CLUSTER = "t105_owner_attempt_fixture"
ACTOR_ROLE = "t105_attempt_app"
ATTESTOR_ROLE = "t105_attempt_fixture"
FLOW = "vk_id_browser_pkce"  # Product flow, not a VK application registration profile.
POLICY = "fixture_owner_attempt_v1"


class AttemptHeld(PermissionError):
    """A fixed, value-safe refusal; no context is written or returned on failure."""


def policy_pin() -> str:
    """Pin current non-secret config; neither the ID nor its digest implies a grant."""
    app_id = settings.VK_APP_ID
    if not isinstance(app_id, str) or re.fullmatch(r"[1-9][0-9]{0,19}", app_id) is None:
        raise AttemptHeld("owner_attempt_policy_unavailable")
    config = catalog_platform_config("vk")
    if config.get("auth_type") != "oauth":
        raise AttemptHeld("owner_attempt_policy_unavailable")
    try:
        fields = [require_config_param(config, name) for name in ("api_version", "oauth_token_url", "redirect_uri")]
    except ValueError:
        raise AttemptHeld("owner_attempt_policy_unavailable") from None
    encoded = json.dumps([POLICY, FLOW, app_id, *fields], ensure_ascii=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


async def _lock_owner(db: AsyncSession) -> tuple[int, int]:
    tenant, actor = current_tenant_id(), get_current_user()
    if (
        is_bypass()
        or type(tenant) is not int
        or tenant <= 0
        or actor is None
        or actor.is_active is not True
        or type(actor.id) is not int
        or actor.id <= 0
    ):
        raise AttemptHeld("owner_attempt_identity_unavailable")
    # Account-plan team writes lock acting User before Tenant. Lock each row
    # explicitly in order (not an ORM identity-map read or unordered join).
    # Never promote this lock order to legacy Tenant -> User mode.
    user = await db.scalar(
        select(User.id).where(User.id == actor.id, User.is_active.is_(True)).with_for_update(read=True, nowait=True)
    )
    workspace = await db.scalar(
        select(Tenant.id).where(Tenant.id == tenant, Tenant.is_active.is_(True)).with_for_update(read=True, nowait=True)
    )
    if user is None or workspace is None:
        raise AttemptHeld("owner_attempt_identity_unavailable")
    member = (
        await db.scalars(
            select(TenantUser.role_id)
            .where(
                TenantUser.tenant_id == tenant,
                TenantUser.user_id == user,
                TenantUser.channel == "web",
                TenantUser.is_active.is_(True),
            )
            .limit(2)
            .with_for_update(read=True, nowait=True)
        )
    ).all()
    if len(member) != 1 or member[0] is None:
        raise AttemptHeld("owner_attempt_identity_unavailable")
    role = await db.scalar(
        select(WorkspaceRole.codename).where(WorkspaceRole.id == member[0]).with_for_update(read=True, nowait=True)
    )
    if role != "owner":
        raise AttemptHeld("owner_attempt_identity_unavailable")
    return tenant, user


async def _fixture_scope(db: AsyncSession) -> dict:
    if not settings.USER_SERVICE_PLANS_ENABLED or settings.DB_SCHEMA != "t12_drill" or not db.in_transaction():
        raise AttemptHeld("owner_attempt_fixture_unavailable")
    allowed = await db.scalar(
        text(
            "SELECT current_database() = :database AND current_setting('cluster_name') = :cluster "
            "AND inet_server_addr() IS NULL AND current_setting('listen_addresses') = '' "
            "AND current_setting('transaction_isolation') = 'read committed' "
            "AND current_user = session_user AND current_user = :actor"
        ),
        {"database": DATABASE, "cluster": CLUSTER, "actor": ACTOR_ROLE},
    )
    if not allowed:
        raise AttemptHeld("owner_attempt_fixture_unavailable")
    # Must have a distinct receipt writer. Table-level checks include implicit
    # ownership and inherited grants; column-level writes are checked separately.
    protected = await db.scalar(
        text(
            f"SELECT NOT has_schema_privilege(current_user, '{SCHEMA}', 'CREATE') "
            f"AND NOT has_table_privilege(current_user, '{SCHEMA}.receipts', 'DELETE, TRUNCATE, TRIGGER') "
            f"AND NOT has_any_column_privilege(current_user, '{SCHEMA}.receipts', 'INSERT, UPDATE') "
            "AND NOT pg_has_role(current_user, :attestor, 'MEMBER')"
        ),
        {"attestor": ATTESTOR_ROLE},
    )
    if not protected:
        raise AttemptHeld("owner_attempt_fixture_unavailable")
    # For any failure the caller must exit its transaction without committing.
    # The app role owns ordinary *fixture* tables; no new role grants in the migration.
    await db.execute(text("SET LOCAL lock_timeout = '1000ms'"))
    try:
        tenant, owner = await _lock_owner(db)
    except DBAPIError as error:
        _raise_lock_hold(error)
        raise
    return {"tenant": tenant, "owner": owner, "policy": policy_pin()}


def _raise_lock_hold(error: DBAPIError) -> None:
    if getattr(error.orig, "sqlstate", None) in {"55P03", "40P01"}:
        raise AttemptHeld("owner_attempt_contended") from None


async def open_fixture_attempt(db: AsyncSession) -> UUID:
    """Create an opaque fixture attempt in the caller's owned transaction."""
    bind = await _fixture_scope(db)
    return await db.scalar(
        text(
            f"INSERT INTO {SCHEMA}.attempts (tenant_id, owner_id, policy_pin) "
            "VALUES (:tenant, :owner, :policy) RETURNING id"
        ),
        bind,
    )


async def finish_fixture_attempt(db: AsyncSession, attempt_id: UUID) -> None:
    """Consume one fixture receipt; does not return any authorization object."""
    if not isinstance(attempt_id, UUID):
        raise AttemptHeld("owner_attempt_unavailable")
    bind = await _fixture_scope(db)
    # Re-evaluated after a concurrent UPDATE; READ COMMITTED and the same
    # transaction's membership locks matter. No retry inside this helper.
    try:
        changed = await db.scalar(
            text(
                f"UPDATE {SCHEMA}.attempts AS attempt SET consumed_at = clock_timestamp() "
                f"FROM {SCHEMA}.receipts AS receipt WHERE attempt.id = :attempt "
                "AND attempt.tenant_id = :tenant AND attempt.owner_id = :owner AND attempt.policy_pin = :policy "
                "AND attempt.consumed_at IS NULL AND clock_timestamp() < attempt.expires_at "
                "AND receipt.attempt_id = attempt.id AND receipt.tenant_id = attempt.tenant_id "
                "AND receipt.owner_id = attempt.owner_id AND receipt.policy_pin = attempt.policy_pin "
                "AND receipt.origin = 'synthetic_fixture' AND receipt.recorded_by = :attestor "
                "AND receipt.recorded_at >= attempt.created_at AND receipt.recorded_at < attempt.expires_at "
                "RETURNING attempt.id"
            ),
            {**bind, "attempt": attempt_id, "attestor": ATTESTOR_ROLE},
        )
    except DBAPIError as error:
        _raise_lock_hold(error)
        raise
    if changed is None:
        raise AttemptHeld("owner_attempt_unavailable")
