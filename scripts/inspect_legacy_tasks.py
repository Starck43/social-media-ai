"""Read-only AgentTask retirement inventory by workspace or schema. No user-defined names, payloads or automatic deletion."""

import argparse
import asyncio
import json
import re

from sqlalchemy import MetaData, String, Table, case, column, func, null, or_, select, table, text, true
from sqlalchemy.dialects.postgresql import JSONB

from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.jobs.recovery_policy import outcome_unconfirmed
from app.models import (
    AgentAction,
    DigestRun,
    DigestSubscription,
    Job,
    Notification,
    NotificationDelivery,
    Source,
    Tenant,
    TenantUser,
    User,
)
from app.models.audit.action_audit_event import ActionAuditEvent
from app.models.planner import LegacyTaskId, Task
from app.models.scheduling.maintenance import MaintenanceSchedule
from app.services.planner.legacy_migration import AGENT_NAMESPACE, _agent_access_fingerprint, _agent_fingerprint
from app.services.task_plans import read_saved_task_plan
from app.tasks.bootstrap import DEFAULT_TASKS, RETIRED_SOURCE_DEFAULTS
from app.tasks.schedule_storage import ScheduleRetired
from scripts.migrations.schedule_archive import history_schedule, schedule_link_table, schedule_model

# Reviewed inbound references on the numbered schema. PostgreSQL confdeltype
# distinguishes SET NULL (n), NO ACTION (a) and CASCADE (c).
SCHEDULE_FOREIGN_KEYS = {
    "agent_task_sources": ("agent_task_id", "agent_task_sources_agent_task_id_fkey", "c"),
    "jobs": ("agent_task_id", "fk_jobs_agent_task", "n"),
    "social_sources": ("owner_task_id", "fk_sources_owner_task_id", "n"),
    "bot_actions": ("agent_task_id", "fk_bot_actions_agent_task_id", "n"),
    "digest_runs": ("agent_task_id", "fk_digest_runs_agent_task", "n"),
    "digest_subscriptions": ("schedule_id", "digest_subscriptions_schedule_id_fkey", "a"),
}
# DROP RESTRICT will not complain about losing these references. The fourth
# outbound key (association to schedule) is already in SCHEDULE_FOREIGN_KEYS.
_EXTERNAL_TARGETS = {
    ("agent_task_sources", "source_id", "agent_task_sources_source_id_fkey", "c", "social_sources"),
    ("agent_tasks", "agent_scenario_id", "fk_agent_tasks_agent_scenario", "n", "agent_scenarios"),
    ("agent_tasks", "tenant_id", "schedules_tenant_id_fkey", "c", "tenants"),
}
_SCHEDULE_TRIGGERS = {
    ("agent_tasks", "guard_task_scenario_binding", "guard_task_binding", 23, ""),
    ("agent_task_sources", "guard_task_source_binding", "guard_task_binding", 23, ""),
    ("agent_tasks", "maintenance_legacy_fence", "fence_maintenance_schedule", 27, ""),
    ("agent_tasks", "maintenance_shadow_fence", "block_maintenance_shadow", 23, "tenant_id,name"),
}
_ROUTINE_LEADS = {
    "check_personal_llm_dispatch_account",
    "check_task_billing_payer_consent",
    "fence_maintenance_schedule",
    "guard_task_binding",
}


async def storage_dependencies(db):
    """Compare catalog evidence, never row data or permission to remove anything.

    Normal dependencies include views and users of the table row types.
    Routine text is only a lead inside this schema. Dynamic SQL and external
    clients still require independent review. Keep DROP RESTRICT as the final check.
    """
    from app.core.config import settings

    targets = """
        WITH targets AS (
            SELECT oid, relname, relnamespace, reltype FROM pg_catalog.pg_class
            WHERE relnamespace = CAST(:schema AS regnamespace)
              AND relname IN ('agent_tasks', 'agent_task_sources') AND relkind = 'r'
        )
    """

    async def rows(sql):
        return (await db.execute(text(targets + sql), {"schema": settings.DB_SCHEMA})).all()

    foreign_keys = await rows(
        """
        SELECT k.confrelid IN (SELECT oid FROM targets) AS inbound,
               c.relname, a.attname, k.conname, k.confdeltype::text, p.relname,
               c.relnamespace = p.relnamespace
               AND b.attname = 'id' AND cardinality(k.conkey) = 1 AND cardinality(k.confkey) = 1
               AND k.convalidated AND NOT k.condeferrable AND k.confupdtype = 'a'
               AND k.confmatchtype = 's'
        FROM pg_catalog.pg_constraint k
        JOIN pg_catalog.pg_class c ON c.oid = k.conrelid
        JOIN pg_catalog.pg_class p ON p.oid = k.confrelid
        LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.conkey[1]
        LEFT JOIN pg_catalog.pg_attribute b ON b.attrelid = p.oid AND b.attnum = k.confkey[1]
        WHERE k.contype = 'f' AND (k.confrelid IN (SELECT oid FROM targets)
                                  OR k.conrelid IN (SELECT oid FROM targets))
    """
    )
    triggers = await rows(
        """
        SELECT t.relname, g.tgname, p.proname, g.tgtype,
               array_to_string(ARRAY(SELECT a.attname FROM unnest(g.tgattr) WITH ORDINALITY AS u(num, pos)
                   JOIN pg_catalog.pg_attribute a ON a.attrelid = t.oid AND a.attnum = u.num ORDER BY u.pos), ','),
               p.pronamespace = t.relnamespace AND g.tgenabled IN ('O','A')
               AND g.tgqual IS NULL AND g.tgnargs = 0
        FROM targets t JOIN pg_catalog.pg_trigger g ON g.tgrelid = t.oid
        JOIN pg_catalog.pg_proc p ON p.oid = g.tgfoid
        WHERE NOT g.tgisinternal
    """
    )
    routines = await rows(
        """
        SELECT proname, pronargs = 0 AND prorettype = 'trigger'::regtype
        FROM pg_catalog.pg_proc WHERE pronamespace = CAST(:schema AS regnamespace)
          AND prosrc ~* 'agent_tasks|agent_task_sources'
    """
    )
    # The inbound keys and column-specific triggers above have their own normal
    # dependencies. Exclude only those objects, never an entire catalog class.
    [(stores, other)] = await rows(
        """
        SELECT (SELECT count(*) FROM targets), count(*) FROM pg_catalog.pg_depend d
        JOIN targets t ON (d.refclassid = 'pg_class'::regclass AND d.refobjid = t.oid)
                       OR (d.refclassid = 'pg_type'::regclass AND d.refobjid = t.reltype)
        WHERE d.deptype = 'n'
          AND NOT EXISTS (SELECT FROM pg_catalog.pg_constraint k
              WHERE d.classid = 'pg_constraint'::regclass AND k.oid = d.objid
                AND k.contype = 'f' AND k.confrelid = t.oid)
          AND NOT EXISTS (SELECT FROM pg_catalog.pg_trigger g
              WHERE d.classid = 'pg_trigger'::regclass AND g.oid = d.objid
                AND g.tgrelid = t.oid AND NOT g.tgisinternal)
    """
    )
    expected = {(table, *spec, "agent_tasks") for table, spec in SCHEDULE_FOREIGN_KEYS.items()}

    def matches(actual, reviewed):
        return len(actual) == len(reviewed) and {tuple(row[:-1]) for row in actual if row[-1]} == reviewed

    return {
        "stores": stores,
        "foreign_keys": sum(row.inbound for row in foreign_keys),
        "triggers": len(triggers),
        "routine_leads": len(routines),
        "other_normal_dependencies": other,
        "catalog_matches": stores == 2
        and not other
        and matches([row[1:] for row in foreign_keys], expected | _EXTERNAL_TARGETS)
        and matches(triggers, _SCHEDULE_TRIGGERS)
        and matches(routines, {(name,) for name in _ROUTINE_LEADS}),
    }


async def _maintenance_cursor_storage(db):
    """Require the permanent cursor table, its receipt fields and workspace ownership keys."""
    from app.core.config import settings

    return await db.scalar(
        text(
            """
        SELECT EXISTS (
            SELECT FROM pg_catalog.pg_class c
            WHERE c.relnamespace = CAST(:schema AS regnamespace) AND c.relname = 'maintenance_schedules'
              AND c.relkind = 'r' AND c.relpersistence = 'p' AND NOT c.relispartition
              AND 14 = (
                SELECT count(*) FROM pg_catalog.pg_attribute a
                WHERE a.attrelid = c.oid AND NOT a.attisdropped AND a.attgenerated = ''
                  AND (a.attname <> 'id' OR a.attidentity = 'd')
                  AND (a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod), a.attnotnull) IN (
                    ('id','integer',true), ('tenant_id','integer',true), ('legacy_id','integer',false),
                    ('name','character varying(100)',true), ('definition_hash','character varying(64)',true),
                    ('enabled','boolean',true), ('next_run_at','timestamp with time zone',true),
                    ('last_run_at','timestamp with time zone',false), ('last_job_id','integer',false),
                    ('legacy_receipt','boolean',true), ('legacy_consent_id','integer',false),
                    ('last_consent_id','integer',false), ('last_checked_at','timestamp with time zone',false),
                    ('last_skip_reason','character varying(32)',false))
              )
              AND 3 = (
                SELECT count(DISTINCT pg_catalog.pg_get_constraintdef(k.oid)) FROM pg_catalog.pg_constraint k
                WHERE k.conrelid = c.oid AND k.contype IN ('p','u') AND k.convalidated
                  AND pg_catalog.pg_get_constraintdef(k.oid) IN (
                    'PRIMARY KEY (id)', 'UNIQUE (tenant_id, name)', 'UNIQUE (legacy_id)')
              )
              AND EXISTS (
                SELECT FROM pg_catalog.pg_constraint k
                JOIN pg_catalog.pg_class t ON t.oid = k.confrelid
                JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attname = 'tenant_id'
                JOIN pg_catalog.pg_attribute b ON b.attrelid = t.oid AND b.attname = 'id'
                WHERE k.conrelid = c.oid AND k.contype = 'f' AND k.convalidated AND NOT k.condeferrable
                  AND t.relnamespace = c.relnamespace AND t.relname = 'tenants'
                  AND k.conkey = ARRAY[a.attnum] AND k.confkey = ARRAY[b.attnum]
                  AND k.confdeltype = 'c' AND k.confupdtype = 'a'
              )
        )
        """
        ),
        {"schema": settings.DB_SCHEMA},
    )


async def _retired_storage_dependencies(db):
    """Inspect the contracted catalog without admitting a parked or incomplete store."""
    from app.tasks.maintenance import check_guards

    report = await storage_dependencies(db)
    # The original catalog_matches describes the six pre-switch foreign keys.
    # Zero old dependencies alone cannot prove that replacement guards survived.
    report["catalog_matches"] = False
    report["profile"] = "retired"
    if report["stores"] or report["routine_leads"] or not await _maintenance_cursor_storage(db):
        return report
    try:
        report["catalog_matches"] = await check_guards(db, allow_parked=False) is False
    except RuntimeError as exc:
        if str(exc) != "maintenance guard missing":
            raise
    return report


async def storage_review(*, retired=False):
    async with async_session_maker() as db, db.begin():
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        if retired:
            return await _retired_storage_dependencies(db)
        return await storage_dependencies(db)


def _references(schedules, column):
    # The six inbound FKs target a globally unique ID. Count all dependencies,
    # including malformed cross-workspace references, without exposing their data.
    return select(func.count()).where(column == schedules.c.id).correlate(schedules).scalar_subquery()


def _plan_links(payload, links):
    try:
        plan = read_saved_task_plan(payload)
    except (TypeError, ValueError):
        return "invalid"
    if plan is None:
        return "absent"
    if plan.source_scope != "selected":
        return "dynamic"
    return "match" if sorted(plan.source_ids) == links else "changed"


def _access_check(row, alias, target, links):
    recorded = alias.details.get("source_ids")
    if not alias.access_fingerprint or not isinstance(recorded, list) or any(type(i) is not int for i in recorded):
        return "unknown"
    if (
        recorded != links
        or target.owner_user_id != target.assignee_id
        or target.visibility != "shared"
        or alias.access_fingerprint != _agent_access_fingerprint(row, target.owner_user_id, links)
    ):
        return "changed"
    if not target.active_owner or target.available != len(links):
        return "unavailable"
    return "match"


async def _compare_standalone(db, tenant_id, report, schedule, bindings):
    """Compare stored evidence only. Never authorize a switch or project raw rows into the report."""
    if not any(not item["is_active"] and item["attached"] is False for item in report.values()):
        return
    # Pre-0176 databases lack the private lane marker. Preserve counts but claim no comparison.
    if not await db.scalar(
        text(
            "SELECT 1 FROM information_schema.columns WHERE table_schema=:schema "
            "AND table_name='social_sources' AND column_name='lane_private'"
        ),
        {"schema": Source.__table__.schema},
    ):
        return
    # Count eligible sources separately. Filtering the links themselves could hide a foreign or private ID.
    links = (
        select(func.array_agg(bindings.c.source_id).label("ids"), func.count(Source.id).label("available"))
        .select_from(bindings)
        .outerjoin(Source, (Source.id == bindings.c.source_id) & Source.available_for_task_binding(tenant_id))
        .where(bindings.c.agent_task_id == schedule.id)
        .correlate(schedule)
        .lateral()
    )
    active_owner = (
        select(TenantUser.id)
        .join(User, User.id == TenantUser.user_id)
        .join(Tenant, Tenant.id == TenantUser.tenant_id)
        .where(
            TenantUser.tenant_id == tenant_id,
            TenantUser.user_id == Task.owner_user_id,
            TenantUser.is_active,
            User.is_active,
            Tenant.is_active,
        )
        .exists()
    )
    query = (
        select(
            schedule,
            LegacyTaskId,
            Task.owner_user_id,
            Task.assignee_id,
            Task.visibility,
            active_owner.label("active_owner"),
            links.c.ids,
            links.c.available,
        )
        .select_from(schedule)
        .join(
            LegacyTaskId,
            (LegacyTaskId.tenant_id == tenant_id)
            & (LegacyTaskId.legacy_namespace == AGENT_NAMESPACE)
            & (LegacyTaskId.legacy_id == schedule.id),
        )
        .join(Task, (Task.tenant_id == tenant_id) & (Task.id == LegacyTaskId.task_id))
        .join(links, true())
        .where(
            schedule.tenant_id == tenant_id,
            schedule.is_active.is_(False),
            LegacyTaskId.readable_mapping(),
            Task.deleted_at.is_(None),
            Task.recurrence_source == "legacy_agent",
        )
        .execution_options(yield_per=100)
    )
    async for target in await db.stream(query):
        row, alias = target[:2]
        details = alias.details or {}
        if (
            details.get("attached") is not False
            or details.get("source_table") != "agent_tasks"
            or "execution_owner" in details
        ):
            continue
        ids = sorted(target.ids or [])
        definition = "unknown"
        if alias.source_fingerprint:
            definition = "match" if alias.source_fingerprint == _agent_fingerprint(row) else "changed"
        report[row.id]["comparison"] = {
            "definition": definition,
            "access": _access_check(row, alias, target, ids),
            "plan_links": _plan_links(row.payload, ids),
        }


def _inventory_query(tenant_id, schedules, bindings):
    fields = schedules.c
    # Brief links use a polymorphic ID with no FK. Include inbox-only events
    # and keep unsettled external attempts separate from terminal history.
    briefs = (
        select(
            Notification.related_entity_id.label("schedule_id"),
            func.count(Notification.id.distinct()).label("events"),
            func.count(NotificationDelivery.id)
            .filter(NotificationDelivery.state.in_(("pending", "sending", "unknown")))
            .label("unresolved"),
        )
        .outerjoin(
            NotificationDelivery,
            (NotificationDelivery.notification_id == Notification.id) & (NotificationDelivery.tenant_id == tenant_id),
        )
        .where(Notification.tenant_id == tenant_id, Notification.related_entity_type == "social_morning_brief")
        .group_by(Notification.related_entity_id)
        .subquery()
    )
    return (
        select(
            fields.id,
            fields.is_active,
            fields.name.in_(tuple(DEFAULT_TASKS | RETIRED_SOURCE_DEFAULTS)).label("bootstrap_name"),
            fields.last_run_at.is_not(None).label("has_run"),
            fields.agent_scenario_id.is_not(None).label("has_scenario"),
            # A malformed or null plan still needs review. Do not return its contents.
            (fields.payload.cast(JSONB) != {}).label("has_payload"),
            fields.payload["task_plan"].is_not(None).label("has_plan_key"),
            fields.last_error.is_not(None).label("has_last_error"),
            case(
                (
                    (LegacyTaskId.resolution == "mapped")
                    & (func.json_typeof(LegacyTaskId.details["attached"]) == "boolean"),
                    LegacyTaskId.details["attached"].as_boolean(),
                )
            ).label("attached"),
            fields.trigger_type.is_not(None).label("has_trigger"),
            func.coalesce(fields.trigger_config.cast(JSONB).not_in([JSONB.NULL, {}]), False).label(
                "has_trigger_config"
            ),
            fields.action_type.is_not(None).label("has_action"),
            fields.rate_limit_per_hour.is_not(None).label("has_rate_limit"),
            fields.cooldown_seconds.is_not(None).label("has_cooldown"),
            fields.dry_run,
            (
                fields.launch_key.is_not(None)
                | fields.launch_fingerprint.is_not(None)
                | fields.launch_job_id.is_not(None)
            ).label("has_launch_identity"),
            LegacyTaskId.resolution,
            _references(schedules, bindings.c.agent_task_id).label("source_links"),
            _references(schedules, Source.owner_task_id).label("owned_sources"),
            _references(schedules, Job.agent_task_id).label("jobs"),
            _references(schedules, AgentAction.agent_task_id).label("actions"),
            _references(schedules, DigestRun.agent_task_id).label("digest_runs"),
            _references(schedules, DigestSubscription.schedule_id).label("subscriptions"),
            func.coalesce(briefs.c.events, 0).label("brief_events"),
            func.coalesce(briefs.c.unresolved, 0).label("brief_unresolved_deliveries"),
        )
        .select_from(schedules)
        .outerjoin(briefs, briefs.c.schedule_id == fields.id)
        .outerjoin(
            LegacyTaskId,
            (LegacyTaskId.tenant_id == fields.tenant_id)
            & (LegacyTaskId.legacy_namespace == AGENT_NAMESPACE)
            & (LegacyTaskId.legacy_id == fields.id),
        )
        .where(fields.tenant_id == tenant_id)
        .order_by(fields.id)
    )


def _pre_maintenance_revision(revision):
    # The frozen numeric history starts at 0119 after baseline_0118.
    # Initial restarted at 0001. Missing maintenance on that graph is drift.
    return bool(re.fullmatch(r"[0-9]{4}", revision)) and "0119" <= revision < "0175"


async def _older_inventory_tables(db):
    """Only pre-maintenance reports can use the original relations without the newer guards."""
    schema = Source.__table__.schema
    versions = table("alembic_version", column("version_num"), schema=schema)
    revision = (await db.scalars(select(versions.c.version_num))).one()
    if not _pre_maintenance_revision(revision):
        return None

    if (await storage_dependencies(db))["stores"] != 2:
        raise RuntimeError("historical schedule storage missing")

    def reflect(session):
        metadata = MetaData(schema=schema)
        connection = session.connection()
        return tuple(
            Table(name, metadata, autoload_with=connection, resolve_fks=False)
            for name in ("agent_tasks", "agent_task_sources")
        )

    return await db.run_sync(reflect)


async def inventory(tenant_id):
    from app.tasks.maintenance import has_maintenance_schedules

    if type(tenant_id) is not int or tenant_id <= 0:
        raise ValueError("invalid workspace")
    async with async_session_maker() as db, db.begin():
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        has_cursors = await has_maintenance_schedules(db)
        older = None if has_cursors else await _older_inventory_tables(db)
        if older is None:
            # A retired store is not evidence that there were zero dependencies.
            schedule = await schedule_model(db)
            schedules, bindings = schedule.__table__, schedule_link_table(schedule)
        else:
            schedules, bindings = older
        # This logical dependency has no FK. An older schema cannot prove a zero count.
        cursors = _references(schedules, MaintenanceSchedule.legacy_id) if has_cursors else null()
        query = _inventory_query(tenant_id, schedules, bindings)
        rows = (await db.execute(query.add_columns(cursors.label("maintenance_cursors")))).mappings()
        report = {row["id"]: dict(row, comparison=None) for row in rows}
        if older is None:
            await _compare_standalone(db, tenant_id, report, schedule, bindings)
        return list(report.values())


def _decision(state, receipt):
    if not state["matches_definition"]:
        return "hold_mismatch"
    if state["unconfirmed"]:
        return "hold_unconfirmed"
    if state["in_flight"]:
        return "hold_in_flight"
    if state["busy"] or receipt in {"receipt_mismatch", "occurrence_mismatch"}:
        return "hold_receipt"
    if state["owner"] == "maintenance":
        return "maintenance"
    if state["enabled"] and state["staged"]:
        return "hold_staged"
    if state["retired_default"]:
        return "review_park" if state["parkable"] else "keep_paused"
    return "review_transfer"


def _receipt(workspace, cursor, job):
    """Report the last scheduler admission separately from authority and handler effects."""
    from app.tasks.cron import next_run_at, resolve_tz
    from app.tasks.maintenance import awaiting_first_run

    if awaiting_first_run(cursor):
        return "awaiting_first_run"
    if job is None or job.run_at != cursor.last_run_at:
        return "receipt_mismatch"
    advanced_at = cursor.last_run_at
    if cursor.last_skip_reason == "empty":
        if cursor.last_checked_at is None or cursor.last_checked_at <= cursor.last_run_at:
            return "occurrence_mismatch"
        advanced_at = cursor.last_checked_at
    expected = next_run_at(DEFAULT_TASKS[cursor.name][0], resolve_tz(workspace), after=advanced_at)
    if cursor.next_run_at != expected:
        return "occurrence_mismatch"
    return job.status if job.status in ("pending", "running", "done", "failed") else "receipt_mismatch"


def _require_audit_scope(tenant_id):
    if (
        type(tenant_id) is not int
        or not 0 < tenant_id <= 2_147_483_647
        or is_bypass()
        or current_tenant_id() != tenant_id
    ):
        raise ValueError("invalid scope")


def execution_hold_counts(tenant_id):
    """Independent counts overlap. A stopped queue row does not settle its run.

    The private rehearsal locks both tables and checks every workspace.
    The operator report always supplies a validated workspace.
    """
    from app.jobs.attempt_budget import ATTEMPT_BUDGET_STOP_PREFIX
    from app.jobs.recovery_policy import OPERATOR_CANCELLED_ERROR, OUTCOME_UNCONFIRMED_PREFIX
    from app.models.planner import TaskRun

    def count(model, condition):
        query = select(func.count()).select_from(model).where(condition)
        if tenant_id is not None:
            query = query.where(model.tenant_id == tenant_id)
        return query.scalar_subquery()

    uncertain = or_(
        Job.error == OPERATOR_CANCELLED_ERROR,
        Job.error.startswith(OUTCOME_UNCONFIRMED_PREFIX),
        Job.error.startswith(ATTEMPT_BUDGET_STOP_PREFIX),
    )
    return select(
        count(Job, Job.status.not_in(("done", "failed"))).label("open_jobs"),
        count(Job, uncertain).label("unconfirmed_jobs"),
        count(TaskRun, TaskRun.status.in_(("pending", "running"))).label("open_runs"),
        count(TaskRun, TaskRun.status == "unknown").label("unknown_runs"),
    )


async def execution_audit(tenant_id):
    """Read queue and run holds without consulting a schedule or exposing its contents."""
    _require_audit_scope(tenant_id)
    async with async_session_maker() as db, db.begin():
        await db.execute(text("SET TRANSACTION READ ONLY"))
        return dict((await db.execute(execution_hold_counts(tenant_id))).mappings().one())


async def brief_writer_audit(tenant_id):
    """Every selector retains a non-FK schedule reference, even after an alias is lost."""
    from app.models.notifications.morning_brief import MorningBriefWriter

    _require_audit_scope(tenant_id)
    async with async_session_maker() as db, db.begin():
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        # Count ownership directly. Joining through schedules would hide orphans.
        total = func.count()
        owner = MorningBriefWriter.writer
        query = select(
            total.label("references"),
            total.filter(owner == "legacy").label("legacy"),
            total.filter(owner == "native").label("native"),
            total.filter(owner == "hold").label("hold"),
            total.filter(MorningBriefWriter.claim_job_id.is_not(None)).label("claimed"),
        ).where(MorningBriefWriter.tenant_id == tenant_id)
        return dict((await db.execute(query)).mappings().one())


async def admission_audit(tenant_id):
    """Overlapping historical counts only. Job and cursor IDs do not prove settlement."""
    _require_audit_scope(tenant_id)
    async with async_session_maker() as db, db.begin():
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        model = await history_schedule(db, tenant_id)
        event = ActionAuditEvent
        cursor = MaintenanceSchedule
        # IDs are text in audit history. Never cast historical input to int
        # or infer its namespace from a colliding numeric ID.
        schedule = event.resource_kind == "agent_task"
        direct = Job.agent_task_id.is_not(None)
        matches_job = schedule & (Job.agent_task_id.cast(String) == event.resource_id)
        total = func.count()
        unresolved = total.filter(model.id.is_(None)) if model is not None else total
        query = (
            select(
                total.label("events"),
                total.filter(event.outcome == "unknown").label("unknown_outcome"),
                unresolved.label("unresolved_schedule"),
                total.filter(event.job_id.is_(None)).label("no_job_id"),
                total.filter(event.job_id.is_not(None), Job.id.is_(None)).label("unresolved_job"),
                total.filter(Job.id.is_not(None), Job.agent_task_id.is_(None)).label("detached_job"),
                total.filter(direct, matches_job).label("direct_job"),
                total.filter(direct, matches_job.is_not(True)).label("conflicting_job"),
                total.filter(Job.created_at != event.occurred_at).label("job_time_drift"),
                total.filter(cursor.id.is_not(None)).label("legacy_cursor_reference"),
            )
            .select_from(event)
            .where(event.tenant_id == tenant_id, event.action == "scheduling.task_admit")
            .outerjoin(Job, (Job.tenant_id == tenant_id) & (Job.id == event.job_id))
            .outerjoin(
                cursor,
                schedule
                & (cursor.tenant_id == tenant_id)
                & cursor.legacy_receipt
                & (cursor.legacy_id.cast(String) == event.resource_id)
                & (cursor.last_job_id == event.job_id),
            )
        )
        if model is not None:
            query = query.outerjoin(
                model,
                schedule & (model.tenant_id == tenant_id) & (model.id.cast(String) == event.resource_id),
            )
        return dict((await db.execute(query)).mappings().one())


async def schedule_review(tenant_id):
    """Report only allowlisted defaults. This snapshot cannot authorize a handoff."""
    from app.core.config import settings
    from app.tasks.maintenance import SYSTEM_NAMES, definition_hash, previous_job, settled
    from scripts.transfer_system_schedule import _snapshot

    if type(tenant_id) is not int or tenant_id <= 0 or is_bypass() or current_tenant_id() != tenant_id:
        raise ValueError("invalid scope")
    async with async_session_maker() as db, db.begin():
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        model = await history_schedule(db, tenant_id)
        workspace = await db.get(Tenant, tenant_id)
        if workspace is None or not workspace.is_active:
            raise ValueError("workspace missing or inactive")
        defaults = SYSTEM_NAMES.union(RETIRED_SOURCE_DEFAULTS)
        tasks = {}
        if model is not None:
            tasks = dict(
                (
                    await db.execute(
                        select(model.name, model.id)
                        .where(model.tenant_id == tenant_id, model.name.in_(defaults))
                        .order_by(model.name)
                    )
                ).all()
            )
        cursors = (
            await db.scalars(select(MaintenanceSchedule).where(MaintenanceSchedule.tenant_id == tenant_id))
        ).all()
        if any(
            row.name not in SYSTEM_NAMES or (model is not None and tasks.get(row.name) != row.legacy_id)
            for row in cursors
        ):
            raise ValueError("unmatched maintenance cursor")
        schedules = []
        for name, task in tasks.items():
            state, _, cursor, job = await _snapshot(db, tenant_id, task, model)
            receipt = _receipt(workspace, cursor, job) if cursor is not None else None
            schedules.append(
                {
                    "name": name,
                    "decision": _decision(state, receipt),
                    "receipt": receipt,
                    **{
                        key: state[key]
                        for key in (
                            "legacy_id",
                            "owner",
                            "enabled",
                            "next_run_at",
                            "in_flight",
                            "unconfirmed",
                            "staged",
                        )
                    },
                }
            )
        # A parked alias is not independently verifiable. Review its cursor
        # and receipt, but never expose an unchecked legacy ID or clear the hold.
        independent = {row.name: row for row in cursors if row.name not in tasks}
        for name, cursor in sorted(independent.items()):
            job = await previous_job(db, cursor, full_history=True)
            receipt = _receipt(workspace, cursor, job)
            state = dict(
                matches_definition=cursor.definition_hash == definition_hash(name),
                in_flight=job is not None and job.status in ("pending", "running"),
                unconfirmed=int(job is not None and outcome_unconfirmed(job.error)),
                busy=receipt != "awaiting_first_run" and not settled(job),
                owner="maintenance",
            )
            decision = _decision(state, receipt)
            if decision == "maintenance" and cursor.legacy_id is not None and settings.DB_SCHEMA == "t12_drill":
                decision = "hold_mismatch"
            schedules.append(
                dict(
                    name=name,
                    decision=decision,
                    receipt=receipt,
                    schedule_id=cursor.id,
                    legacy_id=None,
                    owner="maintenance",
                    enabled=cursor.enabled,
                    next_run_at=cursor.next_run_at.isoformat(),
                    in_flight=state["in_flight"],
                    unconfirmed=state["unconfirmed"],
                    staged=None,
                )
            )
        return {
            "tenant_id": tenant_id,
            "missing": sorted(SYSTEM_NAMES.difference(tasks, independent)),
            "schedules": schedules,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--tenant-id", type=int)
    mode.add_argument(
        "--storage-review", action="store_true", help="Compare schema dependencies without reading tenant data"
    )
    mode.add_argument(
        "--retired-storage-review", action="store_true", help="Check contracted storage and replacement guards"
    )
    scoped = parser.add_mutually_exclusive_group()
    scoped.add_argument(
        "--brief-writer-audit",
        action="store_true",
        help="Count retained Inbox writer references and exit 1 if any remain",
    )
    scoped.add_argument(
        "--execution-audit", action="store_true", help="Report incomplete jobs and runs and exit 1 on any hold"
    )
    scoped.add_argument("--admission-audit", action="store_true", help="Count retained schedule admission references")
    scoped.add_argument("--schedule-review", action="store_true", help="Review system defaults on 0175 or newer")
    args = parser.parse_args()
    if args.execution_audit:
        if args.tenant_id is None:
            parser.error("--execution-audit requires --tenant-id")
        with tenant_scope(args.tenant_id):
            report = asyncio.run(execution_audit(args.tenant_id))
        print(json.dumps(report, sort_keys=True))
        if any(report.values()):
            raise SystemExit(1)
        return
    if args.brief_writer_audit:
        if args.tenant_id is None:
            parser.error("--brief-writer-audit requires --tenant-id")
        with tenant_scope(args.tenant_id):
            report = asyncio.run(brief_writer_audit(args.tenant_id))
        print(json.dumps(report, sort_keys=True))
        if report["references"]:
            raise SystemExit(1)
        return
    if args.admission_audit:
        if args.tenant_id is None:
            parser.error("--admission-audit requires --tenant-id")
        with tenant_scope(args.tenant_id):
            print(json.dumps(asyncio.run(admission_audit(args.tenant_id)), sort_keys=True))
        return
    if args.storage_review or args.retired_storage_review:
        if args.schedule_review:
            parser.error("--schedule-review requires --tenant-id")
        report = asyncio.run(storage_review(retired=args.retired_storage_review))
        print(json.dumps(report, sort_keys=True))
        if not report["catalog_matches"]:
            raise SystemExit(1)
        return
    tenant = args.tenant_id
    if args.schedule_review:
        with tenant_scope(tenant):
            print(json.dumps(asyncio.run(schedule_review(tenant)), sort_keys=True))
        return
    try:
        rows = asyncio.run(inventory(tenant))
    except ScheduleRetired:
        raise SystemExit("Legacy inventory retired. Use --schedule-review or --admission-audit.") from None
    print(json.dumps({"tenant_id": tenant, "schedules": rows}, sort_keys=True))


if __name__ == "__main__":
    main()
