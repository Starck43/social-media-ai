"""Nonrouted, synthetic-only persistence. Never authorizes VK SEARCH."""

from re import fullmatch
from uuid import UUID

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models import Tenant, TenantUser, User, UserCredential
from app.models.identity.vk_finalization_stage import finalized_facts, witnesses

# A role name in an input object is not evidence. Query the actual login role,
# table ownership and current ACL, then compare the persisted, server-derived
# attestor OID. No roles are created or assumed for normal application sessions.
_ATTESTOR = text(
    """
    SELECT a.oid
    FROM pg_catalog.pg_roles a, pg_catalog.pg_roles f
    WHERE a.rolname = 't105_stage_attestor'
      AND f.rolname = 't105_stage_finalizer'
      AND session_user = f.rolname AND current_user = f.rolname
      AND a.oid <> f.oid
      AND NOT pg_catalog.has_schema_privilege(a.oid, 't105_finalization_stage', 'CREATE')
      AND NOT pg_catalog.has_schema_privilege(f.oid, 't105_finalization_stage', 'CREATE')
      AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members WHERE member IN (a.oid, f.oid))
      AND NOT EXISTS (
          SELECT 1 FROM pg_catalog.pg_roles r
          WHERE r.oid IN (a.oid, f.oid)
            AND (NOT r.rolcanlogin OR r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolbypassrls OR r.rolreplication)
      )
      AND NOT EXISTS (
          SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
          WHERE n.nspname = 't105_finalization_stage' AND c.relowner IN (a.oid, f.oid)
      )
      AND NOT EXISTS (
          SELECT 1 FROM pg_catalog.pg_namespace n
          WHERE n.nspname = 't105_finalization_stage' AND n.nspowner IN (a.oid, f.oid)
      )
      AND NOT EXISTS (
          SELECT 1 FROM pg_catalog.pg_roles r
          CROSS JOIN pg_catalog.pg_class c
          JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
          WHERE r.oid IN (a.oid, f.oid) AND n.nspname = 't105_finalization_stage'
            AND c.relname IN ('witnesses', 'finalized_facts')
            AND (
                pg_catalog.has_any_column_privilege(r.oid, c.oid, 'UPDATE')
                OR pg_catalog.has_table_privilege(r.oid, c.oid, 'DELETE,TRUNCATE,TRIGGER')
            )
      )
      AND NOT pg_catalog.has_any_column_privilege(f.oid, 't105_finalization_stage.witnesses', 'INSERT')
      AND NOT pg_catalog.has_any_column_privilege(a.oid, 't105_finalization_stage.finalized_facts', 'INSERT')
      AND NOT pg_catalog.has_column_privilege(a.oid, 't105_finalization_stage.witnesses', 'attested_by', 'INSERT')
      AND NOT pg_catalog.has_column_privilege(f.oid, 't105_finalization_stage.finalized_facts', 'finalized_by', 'INSERT')
    """
)
_PRIVATE_TARGET = text(
    """
    SELECT current_database() = 't105_finalized_stage'
       AND inet_server_addr() IS NULL
       AND current_setting('listen_addresses') = ''
       AND current_setting('cluster_name') = 't105_finalization_fixture'
       AND current_setting('transaction_isolation') = 'read committed'
    """
)


class FinalizationHeld(RuntimeError):
    """Protected rehearsal could not proceed. No authority follows."""


def _normalized(scopes) -> bool:
    return (
        isinstance(scopes, list)
        and 0 < len(scopes) <= 32
        and all(isinstance(s, str) and fullmatch(r"[a-z][a-z0-9_.]{0,63}", s) for s in scopes)
        and scopes == sorted(set(scopes))
    )


def _complete_witness(row) -> bool:
    return (
        row.method == "newsfeed.search"
        and fullmatch(r"[1-9][0-9]{0,19}", row.app_id) is not None
        and row.policy_revision.int != 0
        and row.expected_generation.int != 0
        and _normalized(row.effective_scopes)
        and _normalized(row.required_scopes)
        and set(row.required_scopes) <= set(row.effective_scopes)
    )


async def stage_fixture_finalization(
    session: AsyncSession,
    *,
    attempt_id: UUID,
    synthetic_ciphertext: str,
) -> None:
    """Write fixture ciphertext and a durable linked fact together, or neither.

    The caller owns the outer transaction. Only an authenticated isolated
    finalizer can enter. No provider verifier/issuer, receipt to callers or
    integration with login, refresh or runtime grants.
    """
    if (
        settings.DB_SCHEMA != "t12_drill"
        or not session.in_transaction()
        or type(attempt_id) is not UUID
        or type(synthetic_ciphertext) is not str
        or not 0 < len(synthetic_ciphertext) <= 4096
    ):
        raise FinalizationHeld("private finalization fixture transaction required")
    # Every check and write uses this same verified transaction/connection,
    # including when a session factory has per-mapper binding.
    conn = await session.connection()
    if not await conn.scalar(_PRIVATE_TARGET):
        raise FinalizationHeld("private finalization fixture target required")
    attestor_oid = await conn.scalar(_ATTESTOR)
    if attestor_oid is None:
        raise FinalizationHeld("independent fixture login roles required")

    async with conn.begin_nested():
        witness = (await conn.execute(select(witnesses).where(witnesses.c.attempt_id == attempt_id))).one_or_none()
        if witness is None or witness.attested_by != attestor_oid or not _complete_witness(witness):
            raise FinalizationHeld("no independently stored fixture witness")
        # Match locked_vk_token's User -> newest active personal credential
        # lock order, without importing/altering its ordinary OAuth caller.
        await conn.execute(text("SET LOCAL lock_timeout = '5s'"))
        owner = User.__table__.c
        if (
            await conn.scalar(
                select(owner.id).where(owner.id == witness.owner_id, owner.is_active.is_(True)).with_for_update()
            )
            is None
        ):
            raise FinalizationHeld("active fixture owner required")
        member = TenantUser.__table__.c
        tenant = Tenant.__table__.c
        # This unlocked membership read is intentionally an observation,
        # not a membership lock or an attestation of membership at commit.
        # The generated fact tag preserves this limitation for every insert.
        membership_observed = await conn.scalar(
            select(tenant.id)
            .join(TenantUser.__table__, member.tenant_id == tenant.id)
            .where(
                tenant.id == witness.tenant_id,
                tenant.is_active.is_(True),
                member.user_id == witness.owner_id,
                member.is_active.is_(True),
                member.channel == "web",
            )
            .limit(1)
        )
        if membership_observed is None:
            raise FinalizationHeld("active originating fixture membership must be observed")
        vault = UserCredential.__table__
        c = vault.c
        current = (
            await conn.execute(
                select(c.id, c.vk_search_generation)
                .where(c.user_id == witness.owner_id, c.platform == "vk", c.kind == "user_token", c.is_active.is_(True))
                .order_by(func.coalesce(c.updated_at, c.created_at).desc(), c.id.desc())
                .limit(1)
                .with_for_update()
            )
        ).one_or_none()
        now = await conn.scalar(select(func.clock_timestamp()))
        if (
            current is None
            or current.id != witness.credential_id
            or current.vk_search_generation != witness.expected_generation
            or witness.expires_at <= now
            or await conn.scalar(select(finalized_facts.c.attempt_id).where(finalized_facts.c.attempt_id == attempt_id))
            is not None
        ):
            raise FinalizationHeld("stale, expired or already finalized fixture witness")

        generation = await conn.scalar(
            update(vault)
            .where(c.id == current.id)
            .values(secret_encrypted=synthetic_ciphertext)
            .returning(c.vk_search_generation)
        )
        if not isinstance(generation, UUID) or generation.int == 0 or generation == witness.expected_generation:
            raise FinalizationHeld("fixture write did not produce a fresh generation")
        await conn.execute(
            finalized_facts.insert().values(attempt_id=attempt_id, credential_id=current.id, generation=generation)
        )
