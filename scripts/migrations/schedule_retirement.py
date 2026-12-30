"""One locked PostgreSQL transition for the rehearsal and the offline operator."""

from sqlalchemy import func, select, text

from app.core.config import settings
from app.tasks.maintenance import check_guards
from app.tasks.schedule_storage import require_schedule_storage
from scripts.inspect_legacy_tasks import SCHEDULE_FOREIGN_KEYS, execution_hold_counts, storage_dependencies


def _schema():
    if settings.DB_SCHEMA not in {"t12_drill", "public", "test_schema"}:
        raise ValueError("Unexpected schedule retirement schema")
    return settings.DB_SCHEMA


# Reviewed synthetic inventory. A changed default set requires a new review.
_TRANSFERS = 16
_DISPOSABLE = 4

# Drop only these reviewed constraints. Unexpected dependencies must abort RESTRICT.
_SEALS = {
    "jobs": "t101_jobs_without_schedules",
    "social_sources": "t101_no_owner",
    "bot_actions": "t101_no_action",
    "digest_runs": "t101_no_run",
    "digest_subscriptions": "t101_no_subscription",
}


_RETIRED_TRIGGERS = (
    ("social_sources", "INSERT OR UPDATE OF owner_task_id", "WHEN (NEW.owner_task_id IS NOT NULL)"),
    ("task_billing_payers", "INSERT", ""),
    ("llm_dispatch_receipts", "INSERT", "WHEN (NEW.agent_task_id IS NOT NULL)"),
    ("personal_llm_dispatches", "INSERT", "WHEN (NEW.agent_task_id IS NOT NULL)"),
)


async def _lock_catalog(db, aliases, cursors, *, for_dump=False):
    schema = _schema()
    mode = "SHARE ROW EXCLUSIVE" if for_dump else "ACCESS EXCLUSIVE"
    await db.execute(
        text(
            f"LOCK TABLE {schema}.agent_tasks, {schema}.agent_task_sources, "
            f"{schema}.maintenance_schedules IN {mode} MODE"
        )
    )
    if not await check_guards(db):
        raise RuntimeError("Schedule storage dependencies changed")
    for table, expected in (("agent_tasks", aliases), ("agent_task_sources", 0), ("maintenance_schedules", cursors)):
        if await db.scalar(text(f"SELECT count(*) FROM {schema}.{table}")) != expected:
            if not aliases:
                if for_dump:
                    raise RuntimeError("expected empty schedule store")
                raise RuntimeError("Expected empty synthetic schedules and links")
            raise RuntimeError("Unexpected schedules or links alongside reviewed alias")
    if not (await storage_dependencies(db))["catalog_matches"]:
        raise RuntimeError("Schedule storage dependencies changed")


async def _platform_access(db):
    """Pin owner access in this database without reading login or password fields.

    PostgreSQL row versions change even on a password-only update. A rewrite
    or restore also invalidates the inspection, so inspect again on that copy.
    An empty synthetic installation can have no assigned platform owner.
    """
    schema = _schema()
    await db.execute(
        text(
            f"""
        LOCK TABLE {schema}.users, {schema}.roles, {schema}.tenant_users,
                   {schema}.workspace_roles, {schema}.tenants, {schema}.user_credentials IN SHARE MODE NOWAIT
    """
        )
    )
    rows = await db.execute(
        text(
            f"""
        SELECT u.id, u.xmin::text, u.ctid::text, u.is_active, u.role_id,
               m.id, m.xmin::text, m.ctid::text, m.tenant_id, m.role_id, m.is_active,
               w.codename, t.is_active
          FROM {schema}.users u JOIN {schema}.roles r ON r.id = u.role_id
          LEFT JOIN {schema}.tenant_users m ON m.user_id = u.id
          LEFT JOIN {schema}.workspace_roles w ON w.id = m.role_id
          LEFT JOIN {schema}.tenants t ON t.id = m.tenant_id
         WHERE r.codename = 'superuser'
         ORDER BY u.id, m.id
    """
        )
    )
    # Token rotation between inspection and handoff is expected. Pin the
    # credential identity and owner without selecting secrets or OAuth metadata.
    credentials = await db.execute(
        text(
            f"""
        SELECT c.id, c.user_id, c.platform, c.kind, c.is_active
          FROM {schema}.user_credentials c JOIN {schema}.users u ON u.id = c.user_id
          JOIN {schema}.roles r ON r.id = u.role_id
         WHERE r.codename = 'superuser'
         ORDER BY c.id
    """
        )
    )
    return [tuple(row) for row in rows], [tuple(row) for row in credentials]


async def _retire_schedule_guards(db):
    """Keep the remaining triggers and their identities, including non-task billing checks."""
    schema = _schema()
    from scripts.schema_guards import GUARD_FUNCTIONS

    reject = "RAISE EXCEPTION 'Retired schedule reference' USING ERRCODE='23514';"
    dispatch = GUARD_FUNCTIONS["check_personal_llm_dispatch_account"]
    # This prefix validates receipt identity, account, initiator, membership and admin probes.
    prefix, separator, _ = dispatch.partition("IF NEW.agent_task_id IS NOT NULL THEN")
    if not separator:
        raise RuntimeError("Unexpected personal dispatch guard")
    bodies = {
        "check_personal_llm_dispatch_account": f"{prefix}{separator} {reject} END IF; RETURN NEW; END;",
        "check_task_billing_payer_consent": f"BEGIN {reject} END;",
        "fence_maintenance_schedule": f"BEGIN IF NEW.agent_task_id IS NOT NULL THEN {reject} END IF; RETURN NEW; END;",
        "guard_task_binding": """
            BEGIN
                IF TG_OP='UPDATE' AND NEW.tenant_id<>OLD.tenant_id THEN
                    RAISE EXCEPTION 'Workspace ownership is immutable' USING ERRCODE='23514';
                END IF;
                RETURN NEW;
            END;""",
    }
    for name, body in bodies.items():
        current = await db.scalar(
            text(
                f"""
                SELECT prosrc FROM pg_proc
                 WHERE pronamespace='{schema}'::regnamespace AND proname=:name
                   AND pronargs=0 AND prorettype='trigger'::regtype
                   AND NOT prosecdef AND prolang = (SELECT oid FROM pg_language WHERE lanname='plpgsql')
            """
            ),
            {"name": name},
        )
        expected = GUARD_FUNCTIONS[name].replace("{s}", schema)
        if not current or current.replace(f'"{schema}".', f"{schema}.").split() != expected.split():
            raise RuntimeError("Schedule storage dependencies changed")
        body = body.replace("{s}", schema)
        await db.execute(
            text(
                f"CREATE OR REPLACE FUNCTION {schema}.{name}() RETURNS trigger "
                f"LANGUAGE plpgsql AS $guard$ {body} $guard$"
            )
        )


async def _drop_locked_storage(db):
    """Caller holds the inventory locks and has checked the disposition."""
    schema = _schema()
    if not db.in_nested_transaction():
        raise RuntimeError("Expected removal savepoint")
    await require_schedule_storage(db)
    access = await _platform_access(db)
    for table, seal in _SEALS.items():
        column, fk, _ = SCHEDULE_FOREIGN_KEYS[table]
        await db.execute(
            text(f"ALTER TABLE {schema}.{table} ADD CONSTRAINT {seal} CHECK ({column} IS NULL), DROP CONSTRAINT {fk}")
        )

    # BEFORE checks run before CHECK constraints. Reject stale requests before
    # the existing validators would dereference a missing table (42P01).
    await db.execute(
        text(
            f"""
        CREATE FUNCTION {schema}.t101_refuse_legacy() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Retired schedule reference' USING ERRCODE='23514';
        END $$"""
        )
    )
    for table, events, condition in _RETIRED_TRIGGERS:
        await db.execute(
            text(
                f"CREATE TRIGGER a_t101_retired BEFORE {events} ON {schema}.{table} "
                f"FOR EACH ROW {condition} EXECUTE FUNCTION {schema}.t101_refuse_legacy()"
            )
        )
    await db.execute(
        text(
            f"""
        CREATE FUNCTION {schema}.t101_check_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF EXISTS (SELECT FROM {schema}.llm_dispatch_receipts
                       WHERE dispatch_id = NEW.dispatch_id AND tenant_id = NEW.tenant_id
                         AND agent_task_id IS NOT NULL) THEN
                RAISE EXCEPTION 'Retired schedule receipt' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$"""
        )
    )
    await db.execute(
        text(
            f"""
        CREATE TRIGGER b_t101_receipt BEFORE INSERT ON {schema}.personal_llm_dispatches
        FOR EACH ROW EXECUTE FUNCTION {schema}.t101_check_receipt()"""
        )
    )
    await _retire_schedule_guards(db)
    await db.execute(text(f"DROP TABLE {schema}.agent_task_sources RESTRICT"))
    await db.execute(text(f"DROP TABLE {schema}.agent_tasks RESTRICT"))
    if (await storage_dependencies(db))["routine_leads"] or await check_guards(db, allow_parked=False) is not False:
        raise RuntimeError("Schedule storage was not fully removed")
    if await _platform_access(db) != access:
        raise RuntimeError("platform access changed")


async def _retained_native_holds(db):
    """Count only one-to-one terminal pairs. Neither side authorizes a retry."""
    from app.jobs.recovery_policy import OPERATOR_CANCELLED_ERROR, OUTCOME_UNCONFIRMED_PREFIX
    from app.models import Job
    from app.models.planner import TaskRun
    from app.services.task_run_admission import CANONICAL_JOB_TYPE

    job, run = Job.__table__, TaskRun.__table__
    unknown = (run.c.status == "unknown") & job.c.error.startswith(OUTCOME_UNCONFIRMED_PREFIX)
    cancelled = (run.c.status == "cancelled") & (job.c.error == OPERATOR_CANCELLED_ERROR)
    # Use the full locked inventory, including workspaces outside the caller's scope.
    return (
        await db.execute(
            select(func.count(), func.count().filter(unknown))
            .select_from(job.join(run, job.c.task_run_id == run.c.id))
            .where(
                job.c.tenant_id == run.c.tenant_id,
                job.c.id == run.c.job_id,
                job.c.initiated_by_user_id == run.c.principal_id,
                job.c.job_type == CANONICAL_JOB_TYPE,
                job.c.agent_task_id.is_(None),
                job.c.status == "failed",
                job.c.finished_at.is_not(None),
                run.c.admitted_inputs_encrypted != "",
                unknown | cancelled,
            )
        )
    ).one()


async def _require_disposition(db, *, retain_native_history=False):
    schema = _schema()
    # The operator has a disposition only for empty stores or the one reviewed
    # planner alias. History drills separately exercise retained references.
    await db.execute(
        text(
            f"""
        LOCK TABLE {schema}.jobs, {schema}.task_runs, {schema}.legacy_task_ids, {schema}.task_links,
                   {schema}.morning_brief_writers, {schema}.digest_subscription_occurrences,
                   {schema}.task_billing_payers, {schema}.llm_attempts, {schema}.llm_dispatch_receipts,
                   {schema}.personal_llm_dispatches IN SHARE MODE NOWAIT
    """
        )
    )
    # A detached job can still be provisioning sources or consuming a
    # replay snapshot. Keep the drain stable until the DDL is rolled back.
    holds = (await db.execute(execution_hold_counts(None))).one()
    # Reviewed native history can be retained under both table
    # locks. Never subtract these holds from the operator or transfer audit.
    if holds.open_jobs or holds.open_runs:
        raise RuntimeError("undrained execution")
    if (holds.unconfirmed_jobs or holds.unknown_runs) and (
        not retain_native_history or await _retained_native_holds(db) != (holds.unconfirmed_jobs, holds.unknown_runs)
    ):
        raise RuntimeError("undrained execution")
    if await db.scalar(
        text(
            f"""
        SELECT EXISTS (SELECT FROM {schema}.legacy_task_ids WHERE legacy_namespace = 'agent')
            OR EXISTS (SELECT FROM {schema}.task_links WHERE legacy_namespace = 'agent')
            OR EXISTS (SELECT FROM {schema}.morning_brief_writers)
            OR EXISTS (SELECT FROM {schema}.digest_subscription_occurrences)
            OR EXISTS (SELECT FROM {schema}.task_billing_payers)
            OR EXISTS (SELECT FROM {schema}.llm_attempts WHERE agent_task_id IS NOT NULL)
            OR EXISTS (SELECT FROM {schema}.llm_dispatch_receipts WHERE agent_task_id IS NOT NULL)
            OR EXISTS (SELECT FROM {schema}.personal_llm_dispatches WHERE agent_task_id IS NOT NULL)
    """
        )
    ):
        raise RuntimeError("unreviewed schedule references")
    for table in _SEALS:
        column, _, _ = SCHEDULE_FOREIGN_KEYS[table]
        if await db.scalar(text(f"SELECT EXISTS (SELECT FROM {schema}.{table} WHERE {column} IS NOT NULL)")):
            raise RuntimeError("unreviewed schedule references")


async def _lock_defaults(db):
    schema = _schema()
    from app.tasks.bootstrap import RETIRED_SOURCE_DEFAULTS
    from app.tasks.maintenance import SYSTEM_NAMES, definition_hash, matches_system_definition

    cursors = await db.scalar(text(f"SELECT count(*) FROM {schema}.maintenance_schedules"))
    await _lock_catalog(db, _TRANSFERS + _DISPOSABLE, cursors)
    await _require_disposition(db, retain_native_history=True)
    schedules = (await db.execute(text(f"SELECT * FROM {schema}.agent_tasks"))).all()
    mapped = (await db.execute(text(f"SELECT * FROM {schema}.maintenance_schedules WHERE legacy_id IS NOT NULL"))).all()
    owners = {row.legacy_id: row for row in mapped}
    remaining = {row.tenant_id: SYSTEM_NAMES.union(RETIRED_SOURCE_DEFAULTS) for row in schedules}
    if len(owners) != _TRANSFERS or len(remaining) != 2:
        raise RuntimeError("unexpected restored inventory")
    for row in schedules:
        if row.is_active or not matches_system_definition(row) or row.name not in remaining[row.tenant_id]:
            raise RuntimeError("unexpected restored schedule")
        remaining[row.tenant_id] = remaining[row.tenant_id] - {row.name}
        if row.name in SYSTEM_NAMES:
            owner = owners.pop(row.id, None)
            if not owner or (owner.tenant_id, owner.name, owner.definition_hash) != (
                row.tenant_id,
                row.name,
                definition_hash(row.name),
            ):
                raise RuntimeError("unexpected maintenance owner")
    if owners or any(remaining.values()):
        raise RuntimeError("incomplete restored inventory")
