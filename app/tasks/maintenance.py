"""One independent queue cursor per explicitly transferred maintenance schedule."""

import hashlib
import json
import logging

from sqlalchemy import literal, select, text, union_all

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass
from app.jobs.recovery_policy import outcome_unconfirmed
from app.models import Job, Tenant
from app.models.audit.action_audit_event import ActionAuditEvent
from app.models.managers.job_manager import JobManager
from app.models.scheduling.maintenance import MaintenanceSchedule
from app.services.billing.maintenance_payer import MEMORY_NAMES, current_consent, maintenance_owner
from app.tasks.bootstrap import DEFAULT_TASKS, RETIRED_SOURCE_DEFAULTS
from app.tasks.cron import next_run_at
from app.tasks.maintenance_due import has_due_work

logger = logging.getLogger(__name__)

# Explicit allowlist. Newly added defaults do not become eligible automatically.
SYSTEM_NAMES = frozenset(
    {
        "hourly-learn",
        "weekly-reflect",
        "comms-outbox-dispatch",
        "document-approvals-expire",
        "planner-reminders-dispatch",
        "comms-email-sync",
        "calendar-sync",
        "planner-events-daily",
    }
)


def definition_hash(name):
    if name not in SYSTEM_NAMES:
        raise ValueError("not a system schedule")
    return hashlib.sha256(json.dumps([name, *DEFAULT_TASKS[name]], sort_keys=True).encode()).hexdigest()


def matches_system_definition(row) -> bool:
    """Use the same strict JSON and input checks at handoff and on subsequent reads."""
    retired = row.name in RETIRED_SOURCE_DEFAULTS
    definition = (RETIRED_SOURCE_DEFAULTS if retired else DEFAULT_TASKS).get(row.name)
    return (
        (retired or row.name in SYSTEM_NAMES)
        and json.dumps(definition, sort_keys=True)
        == json.dumps([row.cron_expr, row.job_type, row.payload], sort_keys=True)
        and not row.dry_run
        and row.trigger_config in (None, {})
        and all(
            value is None
            for value in (
                row.launch_key,
                row.launch_fingerprint,
                row.launch_job_id,
                row.trigger_type,
                row.action_type,
                row.rate_limit_per_hour,
                row.cooldown_seconds,
                row.agent_scenario_id,
            )
        )
    )


def matches_maintenance_alias(cursor: MaintenanceSchedule, aliases: dict[str, int | None] | None) -> bool:
    """An absent store differs from a missing row in an intact store."""
    if aliases is None:
        return True
    if cursor.legacy_id is None:
        return cursor.name not in aliases
    return aliases.get(cursor.name) == cursor.legacy_id


async def has_maintenance_schedules(db):
    return await db.scalar(
        text("SELECT to_regclass(format('%I.maintenance_schedules', CAST(:schema AS text))) IS NOT NULL"),
        {"schema": settings.DB_SCHEMA},
    )


async def check_guards(db, *, allow_parked: bool = True) -> bool:
    """Return whether the legacy store is required. Missing guards always stop normal operation."""
    # pg_trigger.tgtype encodes BEFORE/TRUNCATE (34) or BEFORE ROW
    # INSERT (7), INSERT/UPDATE (23), UPDATE/DELETE (27).
    guards = await db.scalar(
        text("""
        SELECT CASE WHEN count(*) = 6 AND
            to_regclass(format('%I.agent_task_sources', CAST(:schema AS text))) IS NULL
            THEN 0 ELSE count(*) END
        FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_proc p ON p.oid=t.tgfoid AND p.pronamespace=n.oid
        WHERE n.nspname=:schema
        AND t.tgenabled IN ('O','A') AND current_setting('session_replication_role')='origin'
        AND t.tgqual IS NULL AND t.tgnargs = 0
        AND (t.tgname,c.relname,p.proname,t.tgtype,
             array_to_string(ARRAY(
               SELECT a.attname FROM unnest(t.tgattr) WITH ORDINALITY AS u(num, pos)
               JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=u.num ORDER BY u.pos
             ), ',')) IN (
          ('maintenance_admission_fence','jobs','fence_maintenance_schedule',23,'agent_task_id,status'),
          ('maintenance_legacy_fence','agent_tasks','fence_maintenance_schedule',27,''),
          ('maintenance_shadow_fence','agent_tasks','block_maintenance_shadow',23,'tenant_id,name'),
          ('maintenance_consents_validate','maintenance_consents','check_maintenance_consent',7,''),
          ('maintenance_consents_immutable','maintenance_consents','reject_maintenance_consents_mutation',27,''),
          ('maintenance_consents_no_truncate','maintenance_consents','reject_maintenance_consents_mutation',34,''))
    """),
        {"schema": settings.DB_SCHEMA},
    )
    if guards == 6:
        return True
    if guards == 4:
        if settings.DB_SCHEMA == "t12_drill":
            # Parking may hide a competing writer. A caller proving exclusive
            # custody needs the same full contraction as an ordinary schema.
            if await _isolated_maintenance_only(db) and (allow_parked or await _contracted_storage(db)):
                return False
        elif await _contracted_storage(db):
            return False
    raise RuntimeError("maintenance guard missing")


async def _contracted_storage(db) -> bool:
    """Require the full replacement contract outside the private parking rehearsal.

    A rename preserves foreign keys, including outbound links from the
    parked tables. Validate the five null checks and the pre-write guards
    before allowing readers to omit schedule, source and launch lookups.
    """
    return await db.scalar(
        text("""
        WITH local_tables AS (
            SELECT oid, relname, relnamespace FROM pg_class WHERE relnamespace = CAST(:schema AS regnamespace)
        )
        SELECT NOT EXISTS (SELECT FROM local_tables WHERE relname IN ('agent_tasks','agent_task_sources'))
          AND NOT EXISTS (
            SELECT FROM pg_constraint k WHERE k.contype = 'f'
            AND ((k.conrelid IN (SELECT oid FROM local_tables) AND k.conname IN (
                    'fk_jobs_agent_task', 'fk_sources_owner_task_id', 'fk_bot_actions_agent_task_id',
                    'fk_digest_runs_agent_task', 'digest_subscriptions_schedule_id_fkey'))
              OR (k.confrelid IN (SELECT oid FROM local_tables) AND k.conname IN (
                    'fk_agent_tasks_agent_scenario', 'schedules_tenant_id_fkey', 'agent_task_sources_source_id_fkey')))
          )
          AND NOT EXISTS (
            SELECT FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
            WHERE p.pronamespace = CAST(:schema AS regnamespace)
              AND t.tgname IN ('maintenance_legacy_fence', 'maintenance_shadow_fence', 'guard_task_source_binding')
          )
          AND 5 = (
            SELECT count(*) FROM pg_constraint k JOIN local_tables c ON c.oid = k.conrelid
            WHERE k.contype = 'c' AND k.convalidated
              AND (c.relname, k.conname, pg_get_expr(k.conbin, k.conrelid)) IN (
                ('jobs', 't101_jobs_without_schedules', '(agent_task_id IS NULL)'),
                ('social_sources', 't101_no_owner', '(owner_task_id IS NULL)'),
                ('bot_actions', 't101_no_action', '(agent_task_id IS NULL)'),
                ('digest_runs', 't101_no_run', '(agent_task_id IS NULL)'),
                ('digest_subscriptions', 't101_no_subscription', '(schedule_id IS NULL)'))
          )
          AND 5 = (
            SELECT count(*) FROM pg_trigger t JOIN local_tables c ON c.oid = t.tgrelid
            JOIN pg_proc p ON p.oid = t.tgfoid AND p.pronamespace = c.relnamespace
            WHERE t.tgenabled IN ('O','A') AND t.tgnargs = 0
              AND (c.relname <> 'social_sources' OR t.tgattr::text = (
                SELECT attnum::text FROM pg_attribute
                WHERE attrelid = c.oid AND attname = 'owner_task_id' AND NOT attisdropped))
              AND (c.relname, t.tgname, p.proname, t.tgtype,
                   coalesce(substring(pg_get_triggerdef(t.oid) FROM ' WHEN (.+) EXECUTE FUNCTION'), '')) IN (
                ('social_sources','a_t101_retired','t101_refuse_legacy',23,'((new.owner_task_id IS NOT NULL))'),
                ('task_billing_payers','a_t101_retired','t101_refuse_legacy',7,''),
                ('llm_dispatch_receipts','a_t101_retired','t101_refuse_legacy',7,'((new.agent_task_id IS NOT NULL))'),
                ('personal_llm_dispatches','a_t101_retired','t101_refuse_legacy',7,'((new.agent_task_id IS NOT NULL))'),
                ('personal_llm_dispatches','b_t101_receipt','t101_check_receipt',7,''))
          )
        """),
        {"schema": settings.DB_SCHEMA},
    )


async def _isolated_maintenance_only(db) -> bool:
    """The four surviving guards alone cannot authorize a cutover.

    This proof is limited to disposable PostgreSQL. The new check blocks
    even direct job inserts with a stale schedule ID. Never infer a switch
    from a dropped table, a constraint name or an unvalidated check.
    """
    return await db.scalar(text("""
        SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''
          AND to_regclass('t12_drill.agent_tasks') IS NULL
          AND to_regclass('t12_drill.agent_task_sources') IS NULL
          AND EXISTS (
            SELECT FROM pg_constraint
            WHERE conrelid = to_regclass('t12_drill.jobs')
              AND conname = 't101_jobs_without_schedules'
              AND contype = 'c' AND convalidated
              AND pg_get_expr(conbin, conrelid) = '(agent_task_id IS NULL)'
          )
        """))


def awaiting_first_run(cursor):
    return not cursor.legacy_receipt and cursor.last_job_id is None and cursor.last_run_at is None


async def previous_job(db, cursor, *, full_history=False, lock_claim=False):
    """Require one matching admission before advancing or restoring a cursor."""
    if cursor.last_job_id is None or cursor.last_run_at is None:
        return None
    _, kind, payload = DEFAULT_TASKS[cursor.name]
    query = (
        select(Job, ActionAuditEvent)
        .join(ActionAuditEvent, (ActionAuditEvent.job_id == Job.id) & (ActionAuditEvent.tenant_id == Job.tenant_id))
        .where(
            Job.id == cursor.last_job_id,
            Job.tenant_id == cursor.tenant_id,
            Job.job_type == kind,
            Job.agent_task_id.is_(None),
            Job.task_run_id.is_(None),
            Job.initiated_by_user_id.is_(None),
            ActionAuditEvent.action.in_(("scheduling.task_admit", "scheduling.maintenance_admit")),
        )
        .execution_options(populate_existing=True)
    )
    if lock_claim:
        query = query.with_for_update(read=True, of=Job)
    if not full_history:
        # The two server defaults share transaction time. Bound each poll by the tenant/time index.
        query = query.where(ActionAuditEvent.occurred_at == Job.created_at)
    rows = (await db.execute(query.limit(2))).all()
    if len(rows) != 1:
        return None
    job, event = rows[0]
    if cursor.legacy_receipt:
        if cursor.legacy_id is None:
            return None
        expected = ("scheduling.task_admit", "agent_task", str(cursor.legacy_id))
    else:
        expected = ("scheduling.maintenance_admit", "maintenance_schedule", str(cursor.id))
    if (
        job.payload != payload
        or event.occurred_at != job.created_at
        or event.actor_kind != "scheduler"
        or event.actor_id != "scheduler"
        or (event.action, event.resource_kind, event.resource_id) != expected
        or event.outcome != "succeeded"
    ):
        return None
    return job


def settled(job):
    return job is not None and job.status in ("done", "failed") and not outcome_unconfirmed(job.error)


async def _admit(tenant_id, schedule_id, expected, now, zone):
    async with async_session_maker() as db, db.begin():
        await JobManager.lock_source_admission(db, tenant_id)
        schedule = await db.scalar(
            select(MaintenanceSchedule)
            .where(
                MaintenanceSchedule.tenant_id == tenant_id,
                MaintenanceSchedule.id == schedule_id,
                MaintenanceSchedule.enabled.is_(True),
                MaintenanceSchedule.next_run_at == expected,
                MaintenanceSchedule.next_run_at <= now,
            )
            .with_for_update()
        )
        if schedule is None or not await db.scalar(select(Tenant.is_active).where(Tenant.id == tenant_id)):
            return False
        if definition_hash(schedule.name) != schedule.definition_hash:
            raise ValueError("maintenance definition changed")
        cron, kind, payload = DEFAULT_TASKS[schedule.name]
        if schedule.legacy_id is None:
            # Native dispatch needs the fences but never the historical mapper.
            await check_guards(db)
        else:
            aliases = await JobManager.maintenance_aliases(db, tenant_id, lock_name=schedule.name)
            if not matches_maintenance_alias(schedule, aliases):
                raise ValueError("maintenance alias changed")
        if not awaiting_first_run(schedule):
            previous = await previous_job(db, schedule)
            if previous is not None and previous.status in ("pending", "running"):
                schedule.last_checked_at = now
                schedule.last_skip_reason = "in_flight"
                return False
            if not settled(previous):
                raise ValueError("maintenance outcome requires reconciliation")
        next_fire = next_run_at(cron, zone, after=now)
        if not await has_due_work(db, kind, tenant_id, now):
            # No admission or receipt. The next poll includes every overdue row,
            # even when its writer committed after this transaction's probe.
            schedule.last_checked_at = now
            schedule.last_skip_reason = "empty"
            schedule.next_run_at = next_fire
            return False
        job = await JobManager().enqueue(
            job_type=kind, payload=dict(payload), tenant_id=tenant_id, run_at=now, session=db
        )
        await ActionAuditEvent.objects.record_success(
            session=db,
            actor_kind="scheduler",
            actor_id="scheduler",
            action="scheduling.maintenance_admit",
            resource_kind="maintenance_schedule",
            resource_id=schedule.id,
            job_id=job.id,
        )
        schedule.legacy_receipt = False
        if schedule.name in MEMORY_NAMES:
            consent = await current_consent(db, schedule) if settings.PERSONAL_BILLING_ENABLED else None
            schedule.last_consent_id = consent.id if consent and not consent.revoked else None
        schedule.last_checked_at = now
        schedule.last_skip_reason = None
        schedule.last_run_at = now
        schedule.last_job_id = job.id
        schedule.next_run_at = next_fire
    return True


def due_schedules(tenant_id, now):
    # One extra slot reports the earliest unknown definition without letting
    # drift hide valid schedules. Normally every due name is registered.
    cursor = MaintenanceSchedule
    names = sorted(SYSTEM_NAMES)
    due = select(cursor.id, cursor.next_run_at).where(
        cursor.tenant_id == tenant_id, cursor.enabled.is_(True), cursor.next_run_at <= now
    )
    drift = (
        due.where(cursor.name.not_in(names))
        .order_by(cursor.next_run_at, cursor.id)
        .limit(literal(1, literal_execute=True))
        .cte()
    )
    has_drift = select(drift).exists()
    # Only pay for individual unique lookups in a workspace with drift.
    # A generic IN plan alone can scan the entire tenant in that case.
    lookups = union_all(*(due.where(cursor.name == name) for name in names)).subquery()
    batch = union_all(
        due.add_columns(literal(0).label("priority")).where(~has_drift),
        select(lookups, literal(0)).where(has_drift),
        select(drift, literal(1)),
    ).subquery()
    return select(batch.c.id, batch.c.next_run_at).order_by(batch.c.priority, batch.c.next_run_at, batch.c.id)


async def tick_maintenance(tenant_id, now, zone):
    """Use the existing poller. Pre-migration workspaces have no transferred cursors."""
    if type(tenant_id) is not int or tenant_id <= 0 or is_bypass() or current_tenant_id() != tenant_id:
        raise PermissionError("maintenance requires the owning workspace")
    stats = {"due": 0, "enqueued": 0, "failed": 0}
    async with async_session_maker() as db:
        if not await has_maintenance_schedules(db):
            return stats
        due = (await db.execute(due_schedules(tenant_id, now))).all()
    stats["due"] = len(due)
    for schedule_id, expected in due:
        try:
            if await _admit(tenant_id, schedule_id, expected, now, zone):
                stats["enqueued"] += 1
        except Exception:
            logger.exception("maintenance admission failed tenant_id=%s schedule_id=%s", tenant_id, schedule_id)
            stats["failed"] += 1
    return stats


async def memory_payer_id(job):
    """Resolve the catalog owner only for a live scheduler claim."""
    from app.jobs.claim_outcomes import JobClaim

    if (
        job.job_type not in {"learn", "reflect"}
        or job.initiated_by_user_id is not None
        or job.agent_task_id is not None
        or current_tenant_id() != job.tenant_id
        or is_bypass()
        or job.status != "running"
    ):
        return None
    async with async_session_maker() as db:
        if not await has_maintenance_schedules(db):
            return None
        await check_guards(db)
        schedules = (
            await db.scalars(
                select(MaintenanceSchedule)
                .join(Tenant, Tenant.id == MaintenanceSchedule.tenant_id)
                .where(
                    Tenant.is_active.is_(True),
                    MaintenanceSchedule.tenant_id == job.tenant_id,
                    MaintenanceSchedule.enabled.is_(True),
                    MaintenanceSchedule.last_job_id == job.id,
                    MaintenanceSchedule.name.in_(MEMORY_NAMES),
                    MaintenanceSchedule.legacy_receipt.is_(False),
                )
                .limit(2)
                .with_for_update(read=True, of=MaintenanceSchedule)
            )
        ).all()
        if len(schedules) != 1:
            return None
        schedule = schedules[0]
        if schedule.definition_hash != definition_hash(schedule.name):
            return None
        stored = await previous_job(db, schedule, lock_claim=True)
        if (
            stored is None
            or stored.status != "running"
            or JobClaim.capture(stored) != JobClaim.capture(job)
            or stored.payload != job.payload
        ):
            return None
        return await maintenance_owner(db, schedule)
