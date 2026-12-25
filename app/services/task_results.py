"""Bounded, permission-aware task outcomes for chat and machine interfaces."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from app.core.database import new_session
from app.core.permissions import get_current_user, has_permission, require_permission
from app.core.pii import PIIError, decrypt_pii
from app.core.tenant_context import current_tenant_id, is_bypass
from app.models.managers.job_manager import JobManager, valid_job_key
from app.services.collection.source_deletion import schedule_selection_status, schedule_source_scope
from app.services.planner.legacy_fingerprint import fingerprint
from app.services.task_contracts import agent_task_url
from app.types import ActionType

PIPELINE_COUNT_KEYS = {
    "sources",
    "items",
    "new_items",
    "collected",
    "analyzed",
    "skipped",
    "error",
    "staged_errors",
    "actions",
    "actions_created",
    "rate_limited",
    "raw_total",
    "raw_selected",
    "raw_processed",
    "needs_review",
    "rejected",
}


def outcome_counts(result: Any) -> dict[str, int]:
    """Expose counters only; diagnostics, prompts and provider bodies stay private."""
    if not isinstance(result, dict):
        return {}
    return {
        key: result[key]
        for key in ("sources", "items", "analyzed", "collected", "skipped", "error")
        if type(result.get(key)) is int and 0 <= result[key] <= 1_000_000_000
    }


def _pipeline_outcome(raw: Any, *, can_view_preview: bool) -> dict[str, Any] | None:
    """Project the current composed-run receipt without provider diagnostics."""
    if not isinstance(raw, dict):
        return None
    pipeline = raw.get("pipeline")
    stages = pipeline.get("stages") if isinstance(pipeline, dict) else None
    if not isinstance(stages, dict):
        # Final job results may expose the same stages directly.
        stages = raw.get("stages")
    if not isinstance(stages, dict):
        return None
    projected: dict[str, Any] = {"version": 1, "stages": {}}
    for name in ("collect", "analyze", "digest"):
        value = stages.get(name)
        if not isinstance(value, dict):
            continue
        state = value.get("state", value.get("status"))
        if state not in {
            "started",
            "complete",
            "completed",
            "failed",
            "partial",
            "skipped",
            "review_required",
            "unknown",
        }:
            state = "unknown"
        receipt = value.get("result") if isinstance(value.get("result"), dict) else value
        stage: dict[str, Any] = {"status": "complete" if state == "completed" else state}
        reported_status = receipt.get("status")
        if reported_status in {
            "started",
            "complete",
            "completed",
            "failed",
            "partial",
            "skipped",
            "review_required",
            "unknown",
        }:
            stage["status"] = "complete" if reported_status == "completed" else reported_status
        counts = outcome_counts(receipt)
        nested_counts = receipt.get("counts")
        if isinstance(nested_counts, dict):
            counts.update(
                {
                    key: value
                    for key, value in nested_counts.items()
                    if key in PIPELINE_COUNT_KEYS and type(value) is int and 0 <= value <= 1_000_000_000
                }
            )
        if type(receipt.get("analysis_count")) is int and 0 <= receipt["analysis_count"] <= 1_000_000_000:
            counts["analysis_count"] = receipt["analysis_count"]
        if counts:
            stage["counts"] = counts
        if name == "digest":
            for key in ("report_start", "report_end", "group_by"):
                item = receipt.get(key)
                if isinstance(item, str) and len(item) <= 80:
                    stage[key] = item
            if type(receipt.get("time_breakdown")) is bool:
                stage["time_breakdown"] = receipt["time_breakdown"]
            if type(receipt.get("generated")) is bool:
                stage["generated"] = receipt["generated"]
            if receipt.get("generated") is True:
                stage["generated_count"] = 1
            delivered = receipt.get("delivered")
            if type(delivered) is int and 0 <= delivered <= 1_000_000:
                stage["delivered"] = delivered
            preview = receipt.get("preview_text", receipt.get("text"))
            if can_view_preview and isinstance(preview, str):
                stage["preview_text"] = preview[:5_000]
        projected["stages"][name] = stage
    return projected if projected["stages"] else None


async def task_pipeline_outcome(raw: Any, *, can_view_preview: bool = False, session=None) -> dict[str, Any] | None:
    """Project a pipeline and resolve its current delivery receipt for authorized readers."""
    result = _pipeline_outcome(raw, can_view_preview=can_view_preview)
    if result is None or not can_view_preview or not isinstance(raw, dict):
        return result
    digest = result["stages"].get("digest")
    reference = raw.get("task_digest_delivery")
    if not isinstance(digest, dict) or not isinstance(reference, dict):
        return result
    run_id = reference.get("run_id")
    generation = reference.get("generation")
    if (
        type(run_id) is not int
        or run_id <= 0
        or not isinstance(generation, str)
        or not generation
        or len(generation) > 128
    ):
        return result
    from app.services.task_digest_delivery import read_task_digest_delivery

    delivery = await read_task_digest_delivery({"run_id": run_id, "generation": generation}, session=session)
    if not isinstance(delivery, dict):
        return result
    state = delivery.get("status")
    if state not in {"sent", "uncertain", "blocked", "partial", "failed", "requires_review", "unavailable"}:
        return result
    safe_delivery: dict[str, Any] = {"status": state}
    for key in ("sent_parts", "total_parts", "uncertain_parts", "blocked_parts", "rejected_parts", "pending_parts"):
        value = delivery.get(key)
        if type(value) is int and 0 <= value <= 100_000:
            safe_delivery[key] = value
    digest["delivery"] = safe_delivery
    if type(safe_delivery.get("sent_parts")) is int:
        digest["delivered"] = safe_delivery["sent_parts"]
    return result


@dataclass(frozen=True)
class _RetainedSchedule:
    id: int
    name: str
    job_type: str
    cron_expr: str
    last_status: str | None
    launch_job_id: int | None
    is_active: bool = False
    payload: dict | None = None
    selected_ids: tuple[int, ...] = ()
    next_run_at: None = None
    last_error: None = None
    agent_scenario_id: None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    last_run_at: datetime | None = None


def _retained_plan(alias, task, identity):
    """Only the original owner may open a sealed selection at its exact mirror revision."""
    from app.core.access_catalog import workspace_grants
    from app.services.task_plans import read_saved_task_plan

    tenant, actor, role = identity
    details = dict(alias.details)
    token = details.pop("retained_plan")
    if (
        not isinstance(token, str)
        or task.owner_user_id != actor
        or task.assignee_id != actor
        or task.visibility != "shared"
        or not alias.source_fingerprint
        or not alias.access_fingerprint
        or not alias.source_updated_at
        or details.get("job_type") != "collect"
        or "retained_dates" not in details
        or ("source", ActionType.VIEW) not in workspace_grants(role)
        or not has_permission(get_current_user(), "source", ActionType.VIEW)
    ):
        return None
    binding = fingerprint(
        [
            tenant,
            alias.legacy_id,
            task.id,
            actor,
            task.version,
            alias.source_fingerprint,
            alias.access_fingerprint,
            alias.source_updated_at,
            details,
        ]
    )
    prefix = f"schedule-plan:v1:{binding}:"
    try:
        sealed = decrypt_pii(token)
        if not sealed or not sealed.startswith(prefix):
            return None
        name, payload = json.loads(sealed[len(prefix) :])
        plan = read_saved_task_plan(payload)
    except (PIIError, ValueError, TypeError):
        return None
    if (
        not isinstance(name, str)
        or not plan
        or plan.source_scope != "selected"
        or plan.platforms != ("vk",)
        or plan.pipeline is not None
        or plan.scenario_id is not None
        or sorted(payload) != details.get("payload_keys")
        or sorted(plan.source_ids) != details.get("source_ids")
        or any(source > 2_147_483_647 for source in plan.source_ids)
    ):
        return None
    return name, payload, plan.source_ids


def _attachment_prefix(alias, parent, actor):
    """Bind the issued title to its private parent, independently of the editable parent title."""
    metadata = dict(alias.details)
    metadata.pop("retained_name", None)
    if (
        parent.owner_user_id != actor
        or parent.assignee_id not in (None, actor)
        or parent.visibility != "private"
        or parent.recurrence_source != "planner"
        or not alias.source_fingerprint
        or not alias.access_fingerprint
        or not alias.source_updated_at
        or metadata["job_type"] != "collect"
        or not isinstance(metadata.get("retained_dates"), dict)
        or "retained_plan" in metadata
        or metadata["retained_result"]["launch_job_id"] is not None
    ):
        return None
    binding = fingerprint(
        [
            alias.tenant_id,
            alias.legacy_id,
            parent.id,
            actor,
            parent.assignee_id,
            parent.version,
            alias.source_fingerprint,
            alias.access_fingerprint,
            alias.source_updated_at,
            metadata,
        ]
    )
    return f"schedule-attachment:v1:{binding}:"


def _retained_schedule(alias, task, identity, *, storage_sealed):
    """Read only frozen receipts. Never reconstruct an editable plan."""
    details = alias.details
    receipt = details.get("retained_result")
    if (
        not isinstance(receipt, dict)
        or set(receipt) != {"last_status", "launch_job_id"}
        or details.get("source_table") != "agent_tasks"
        or details.get("is_active") is not False
        or "next_run_at" not in details
        or details["next_run_at"] is not None
        or "agent_scenario_id" not in details
        or details["agent_scenario_id"] is not None
        or "execution_owner" in details
        or not isinstance(details.get("job_type"), str)
        or not isinstance(details.get("cron_expr"), str)
        or receipt["last_status"] not in (None, "ok", "failed", "skipped")
    ):
        return None
    attachment = details.get("attached") is True
    if attachment:
        if not storage_sealed:
            return None
        prefix = _attachment_prefix(alias, task, identity[1])
        if not prefix:
            return None
    elif details.get("attached") is not False or task.recurrence_source != "legacy_agent":
        return None
    else:
        prefix = f"schedule:v1:{alias.tenant_id}:{alias.legacy_id}:{alias.task_id}:{alias.source_fingerprint}:"
    launch_id = receipt["launch_job_id"]
    if launch_id is not None and (type(launch_id) is not int or not 0 < launch_id <= 2_147_483_647):
        return None
    dates = details.get("retained_dates")
    created = last_run = None
    if "retained_dates" in details:
        if (
            not isinstance(dates, dict)
            or set(dates) != {"created_at", "last_run_at"}
            or alias.source_updated_at is None
        ):
            return None
        try:
            created = datetime.fromisoformat(dates["created_at"])
            if dates["last_run_at"] is not None:
                last_run = datetime.fromisoformat(dates["last_run_at"])
        except (ValueError, TypeError):
            return None
        if created.tzinfo is None or (last_run and last_run.tzinfo is None):
            return None
    # Keep the name inside the plan seal so stripping the plan cannot
    # turn it into a readable standalone name receipt.
    if "retained_plan" in details:
        plan = _retained_plan(alias, task, identity)
        if plan is None:
            return None
        name, payload, selected_ids = plan
    else:
        if details.get("payload_keys") != [] or details.get("source_ids") != []:
            return None
        # The canonical title remains editable. Only the original, sealed name
        # belongs to this issued schedule, even when the mapping still resolves.
        token = details.get("retained_name")
        if not isinstance(token, str):
            return None
        try:
            sealed = decrypt_pii(token)
        except PIIError:
            return None
        if not sealed or not sealed.startswith(prefix):
            return None
        name, payload, selected_ids = sealed[len(prefix) :], None, ()
    return _RetainedSchedule(
        alias.legacy_id,
        name,
        details["job_type"],
        details["cron_expr"],
        receipt["last_status"],
        launch_id,
        payload=payload,
        selected_ids=selected_ids,
        created_at=created,
        updated_at=alias.source_updated_at,
        last_run_at=last_run,
    )


# Even a damaged archive owns the issued ID. A surviving name or timestamp
# must not reopen the live payload if the rest of the receipt is missing.
_RETAINED_FIELDS = frozenset({"retained_result", "retained_plan", "retained_dates", "retained_name"})


async def _history_actor(db):
    from app.core.access_catalog import workspace_grants
    from app.services.planner.canonical_tasks import task_service

    if not valid_job_key(current_tenant_id()):
        return None
    try:
        identity = await task_service._actor(db, ActionType.VIEW, member_channel="web")
    except PermissionError:
        return None
    if ("agenttask", ActionType.VIEW) in workspace_grants(identity[2]):
        return identity
    return None


async def _visible_schedules(db, tenant, schedules):
    """Check all frozen selections in one bounded query before pagination or raw v1 output."""
    from sqlalchemy import select

    from app.models import Source

    ids = {i for schedule in schedules if isinstance(schedule, _RetainedSchedule) for i in schedule.selected_ids}
    if not ids:
        return schedules
    available = set(
        await db.scalars(select(Source.id).where(Source.available_for_task_binding(tenant), Source.id.in_(ids)))
    )
    return [
        schedule
        for schedule in schedules
        if not isinstance(schedule, _RetainedSchedule) or available.issuperset(schedule.selected_ids)
    ]


async def schedule_write_transferred(task_id: int) -> bool | None:
    """Return the retired command's transfer flag, or None if no guidance is visible."""
    from sqlalchemy import and_, select

    from app.models.planner import LegacyTaskId, Task
    from app.models.planner.legacy import AGENT_NAMESPACE
    from app.services.planner.canonical_tasks import task_service

    tenant = current_tenant_id()
    if is_bypass() or not valid_job_key(tenant) or not valid_job_key(task_id):
        return None
    scope = and_(
        LegacyTaskId.tenant_id == tenant,
        LegacyTaskId.legacy_namespace == AGENT_NAMESPACE,
        LegacyTaskId.legacy_id == task_id,
    )
    owner = LegacyTaskId.details["execution_owner"].as_string()
    async with new_session() as db:
        table = await JobManager._history_table(db, tenant)
        if table is not None:
            # A live row blocks writes even before mapping or after a transferred card is deleted.
            query = (
                select(owner)
                .select_from(table)
                .outerjoin(LegacyTaskId, scope)
                .where(table.c.id == task_id, table.c.tenant_id == tenant)
            )
        else:
            context = await _history_actor(db)
            if not context or not task_service.action_allowed(context, ActionType.VIEW):
                return None
            _, actor, role = context
            query = (
                select(owner)
                .select_from(LegacyTaskId)
                .join(Task, (Task.tenant_id == tenant) & (Task.id == LegacyTaskId.task_id))
                .where(scope, LegacyTaskId.readable_mapping(), task_service.visibility(actor, role))
            )
        row = (await db.execute(query)).one_or_none()
        # A missing owner on an existing row still warrants a refusal with a resolver link.
        return None if row is None else row[0] == "task_trigger"


def _history_target_fields():
    from sqlalchemy.orm import load_only

    from app.models.planner import Task

    return load_only(
        Task.recurrence_source, Task.owner_user_id, Task.assignee_id, Task.visibility, Task.version, raiseload=True
    )


def _schedule_columns(schedule, view: Literal["summary", "v1", "configuration", "result"]):
    """Keep v1 payloads and diagnostics out of the unpaginated agent list."""
    common = (
        schedule.id,
        schedule.name,
        schedule.cron_expr,
        schedule.job_type,
        schedule.is_active,
        schedule.last_status,
    )
    if view == "summary":
        return *common, schedule.next_run_at
    if view == "configuration":
        return *common, schedule.payload
    if view == "result":
        return *common, schedule.payload, schedule.launch_job_id
    if view == "v1":
        return (
            *common,
            schedule.payload,
            schedule.next_run_at,
            schedule.last_run_at,
            schedule.last_error,
            schedule.agent_scenario_id,
            schedule.created_at,
            schedule.updated_at,
        )
    raise ValueError("Unknown schedule view")


def _require_schedule_operator() -> None:
    from sqlalchemy import inspect

    from app.core.permissions import require_operator_scope

    require_operator_scope()
    actor = get_current_user()
    # The CLI preloads the active user and role. Never lazy-load either for authorization.
    state = inspect(actor, raiseerr=False)
    if (
        state is None
        or {"id", "is_active", "role"} & state.unloaded
        or not valid_job_key(actor.id)
        or not actor.is_active
        or not actor.is_platform_admin
    ):
        raise PermissionError("Active platform admin required")


async def operator_schedule_list():
    """The authenticated operator lists original schedules across workspaces."""
    from sqlalchemy import select

    from app.models import Tenant
    from app.tasks.schedule_storage import ScheduleRetired

    _require_schedule_operator()
    if not is_bypass() or current_tenant_id() is not None:
        raise PermissionError("Platform scope required")
    async with new_session() as db:
        # This is the sole cross-workspace projection. Never broaden the
        # member reader to accept platform bypass for this command.
        try:
            table = await JobManager._schedule_table(db)
        except ScheduleRetired:
            return []

        return (
            await db.execute(
                select(*_schedule_columns(table.c, "summary"), Tenant.slug)
                .select_from(table)
                .outerjoin(Tenant, Tenant.id == table.c.tenant_id)
                .where(table.c.id > 0)
                .order_by(table.c.id)
            )
        ).all()


async def operator_schedule_hint(name: str) -> int | None:
    """Resolve only an issued name within the operator's explicitly selected workspace."""
    from sqlalchemy import select

    _require_schedule_operator()
    tenant = current_tenant_id()
    if is_bypass() or not valid_job_key(tenant):
        raise PermissionError("A concrete workspace is required")
    async with new_session() as db:
        table = await JobManager._history_table(db, tenant)
        if table is None:
            return None
        return await db.scalar(
            select(table.c.id).where(table.c.tenant_id == tenant, table.c.name == name, table.c.id > 0)
        )


async def schedule_history(*, limit=None, offset=0, summary_only: bool = False):
    """Stream in issued ID order. Rejected receipts never consume a page slot."""
    from sqlalchemy import and_, select
    from sqlalchemy.orm import Bundle

    from app.models.planner import LegacyTaskId, Task
    from app.models.planner.legacy import AGENT_NAMESPACE
    from app.services.planner.canonical_tasks import task_service

    async with new_session() as db:
        identity = await _history_actor(db)
        if not identity:
            return []
        tenant, actor, role = identity
        mapped = task_service.action_allowed(identity, ActionType.VIEW)
        scope = and_(LegacyTaskId.tenant_id == tenant, LegacyTaskId.legacy_namespace == AGENT_NAMESPACE)
        table = await JobManager._history_table(db, tenant)
        if table is not None:
            fields = _schedule_columns(table.c, "summary" if summary_only else "v1")
            query = (
                select(LegacyTaskId, Task, Bundle("schedule", *fields))
                .select_from(table)
                .outerjoin(LegacyTaskId, and_(scope, LegacyTaskId.legacy_id == table.c.id))
                .where(table.c.tenant_id == tenant, table.c.id > 0)
                .order_by(table.c.id)
            )
        else:
            if not mapped:
                return []
            # The shared alias key is wider than the original schedule ID.
            query = (
                select(LegacyTaskId, Task)
                .select_from(LegacyTaskId)
                .where(scope, LegacyTaskId.legacy_id.between(1, 2_147_483_647))
                .order_by(LegacyTaskId.legacy_id)
            )
        query = query.outerjoin(
            Task,
            and_(
                Task.tenant_id == tenant,
                Task.id == LegacyTaskId.task_id,
                LegacyTaskId.readable_mapping(),
                task_service.visibility(actor, role),
                mapped,
            ),
        ).options(_history_target_fields())
        # 50 plans × 500 selected IDs = at most 25,000 ID parameters per source query.
        rows = await db.stream(query.execution_options(yield_per=50))
        page = []
        try:
            async for batch in rows.partitions(50):
                candidates = []
                for row in batch:
                    alias, target = row[:2]
                    schedule = row[2] if table is not None else None
                    if alias is not None:
                        if target is None:
                            continue
                        if not _RETAINED_FIELDS.isdisjoint(alias.details or {}):
                            schedule = _retained_schedule(alias, target, identity, storage_sealed=table is None)
                            if not schedule or schedule.created_at is None:
                                continue
                    if schedule is not None:
                        candidates.append(schedule)
                for schedule in await _visible_schedules(db, tenant, candidates):
                    if offset:
                        offset -= 1
                        continue
                    page.append(schedule)
                    if len(page) == limit:
                        return page
        finally:
            await rows.close()
        return page


async def schedule_detail(task_id: int):
    async with new_session() as db:
        schedule = await _history_subject(db, task_id, view="v1")
    if isinstance(schedule, _RetainedSchedule) and schedule.created_at is None:
        return None
    return schedule


async def _history_subject(db, task_id: int, *, view: Literal["v1", "configuration", "result"] = "result"):
    """Resolve a schedule ID in its original namespace, including pre-mapping receipts."""
    from sqlalchemy import select

    from app.models.planner import LegacyTaskId, Task
    from app.models.planner.legacy import AGENT_NAMESPACE
    from app.services.planner.canonical_tasks import task_service
    from app.tasks.schedule_storage import legacy_schedules_available

    if not valid_job_key(task_id):
        return None
    context = await _history_actor(db)
    if not context:
        return None
    tenant, actor, role = context
    identity = (
        LegacyTaskId.tenant_id == tenant,
        LegacyTaskId.legacy_namespace == AGENT_NAMESPACE,
        LegacyTaskId.legacy_id == task_id,
    )
    # An unreadable mapping must still suppress the pre-mapping fallback.
    row = (
        await db.execute(
            select(LegacyTaskId, LegacyTaskId.readable_mapping()).where(*identity).with_for_update(read=True)
        )
    ).one_or_none()
    if row is not None:
        alias, readable = row
        if not readable or not task_service.action_allowed(context, ActionType.VIEW):
            return None
        target = await db.scalar(
            select(Task)
            .where(Task.tenant_id == tenant, Task.id == alias.task_id, task_service.visibility(actor, role))
            .options(_history_target_fields())
        )
        if target is None:
            return None
        if not _RETAINED_FIELDS.isdisjoint(alias.details or {}):
            sealed = alias.details.get("attached") is True and not await legacy_schedules_available(db)
            schedule = _retained_schedule(alias, target, context, storage_sealed=sealed)
            if schedule is None or not await _visible_schedules(db, tenant, [schedule]):
                return None
            return schedule

    # Unarchived plans, attached schedules and pre-mapping launches still depend
    # on the old reader. A missing alias is not proof of a visible one.
    table = await JobManager._history_table(db, tenant)
    if table is None:
        return None

    query = select(*_schedule_columns(table.c, view)).where(table.c.tenant_id == tenant, table.c.id == task_id)
    if row is None:
        query = query.where(~select(LegacyTaskId.id).where(*identity).exists())
    return (await db.execute(query)).one_or_none()


async def _task_definition(db, task: Any) -> dict[str, Any]:
    """Return an allowlisted task view and its canonical saved plan only."""
    from app.services.task_plans import TaskPlanError, read_saved_task_plan, task_plan_block

    payload = task.payload if isinstance(task.payload, dict) else {}
    result: dict[str, Any] = {
        "id": task.id,
        "name": task.name,
        "job_type": task.job_type,
        "active": task.is_active is True,
        "last_status": task.last_status,
        "cron": task.cron_expr,
        "task_url": agent_task_url(task.id),
        "plan": None,
        "plan_status": "legacy",
    }
    try:
        parsed = read_saved_task_plan(payload)
    except (TaskPlanError, TypeError, ValueError):
        result["plan_status"] = "unavailable"
        return result
    if parsed is None:
        return result

    actor = get_current_user()
    if not has_permission(actor, "source", ActionType.VIEW):
        result["plan_status"] = "source_access_required"
        return result
    if parsed.scenario_id is not None and not has_permission(actor, "agentscenario", ActionType.VIEW):
        result["plan_status"] = "scenario_access_required"
        return result

    plan = task_plan_block(parsed)
    # Sealed selections were already checked against active shared sources.
    # Live definitions must still agree with the execution relationship table.
    if parsed.source_scope == "selected" and not isinstance(task, _RetainedSchedule):
        status = await schedule_selection_status(db, task.id, parsed.source_ids)
        if status != "available":
            result["plan_status"] = status
            return result
    result["plan"] = plan
    result["plan_status"] = "available"
    return result


@require_permission("agenttask", ActionType.VIEW)
async def task_configuration(task_id: int) -> dict | None:
    """Read task-editing inputs without returning raw payload/provider fields."""
    if type(task_id) is not int or task_id <= 0:
        raise ValueError("A persisted task ID is required")
    if not valid_job_key(current_tenant_id()) or is_bypass():
        raise PermissionError("A concrete workspace is required")
    async with new_session() as db:
        task = await _history_subject(db, task_id, view="configuration")
        return await _task_definition(db, task) if task is not None else None


@require_permission("agenttask", ActionType.VIEW)
async def task_result(task_id: int, *, job_id: int | None = None, limit: int = 5) -> dict | None:
    """Read one task's retained run and permitted analyses without launching work."""
    if type(task_id) is not int or task_id <= 0:
        raise ValueError("A persisted task ID is required")
    if job_id is not None and (type(job_id) is not int or job_id <= 0):
        raise ValueError("Invalid job ID")
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError("Result limit must be between 1 and 10")
    if not valid_job_key(current_tenant_id()) or is_bypass():
        raise PermissionError("A concrete workspace is required")
    if job_id is not None and job_id > 2_147_483_647:
        return None
    async with new_session() as db:
        task = await _history_subject(db, task_id)
        return await _result_for_schedule(db, task, job_id=job_id, limit=limit)


async def _scope_schedule_progress(db, progress: dict, task_id: int) -> None:
    """Filter the decoded snapshot, including record segments outside the current item window."""
    from app.models import Source

    metrics = progress["records"].values()
    ids = {item["source_id"] for item in progress["items"] if 0 < item.get("source_id", 0) <= 2_147_483_647}
    ids.update(segment["source_id"] for group in metrics for segment in group["segments"] if segment["source_id"])
    allowed = set()
    if ids:
        visible = (
            await Source.objects.filter(schedule_source_scope(current_tenant_id(), task_id), id__in=ids, session=db)
            .values(Source.id)
            .rows()
        )
        allowed = {source_id for (source_id,) in visible}
    progress["items"] = [item for item in progress["items"] if item.get("source_id") in allowed]
    if not any(item["state"] == "running" and item["name"] == progress["current"] for item in progress["items"]):
        progress["current"] = None
    for group in metrics:
        # Zero is the aggregate for the tail beyond the segment limit.
        group["segments"] = [s for s in group["segments"] if s["source_id"] == 0 or s["source_id"] in allowed]


async def _result_for_schedule(db, task, *, job_id: int | None = None, limit: int = 5):
    """Project only the exact legacy job or an issued pruned receipt."""
    from app.models import AIAnalytics, Job

    if task is None:
        return None
    jobs = Job.objects.filter(agent_task_id=task.id, task_run_id=None, session=db)
    job = await jobs.filter(id=job_id).first() if job_id is not None else await jobs.order_by(Job.id.desc()).first()
    if job is None:
        # A pruned launch is evidence of a missing job only. Never use
        # its number to identify a live job owned by a different run.
        if job_id is not None and task.launch_job_id != job_id:
            return None
        if task.launch_job_id is not None and await Job.objects.filter(id=task.launch_job_id, session=db).exists():
            return None
    result: dict[str, Any] = {
        "task_id": task.id,
        "status": task.last_status,
        "task_url": agent_task_url(task.id),
        "job_id": job.id if job is not None else task.launch_job_id,
        "job_status": job.status if job is not None else "unavailable",
        "counts": {},
        "analyses": [],
        "coverage": "not_available" if job is None else "partial_or_bounded",
        "task": await _task_definition(db, task),
    }
    if job is None:
        return result
    raw = job.result if isinstance(job.result, dict) else {}
    result["counts"] = outcome_counts(raw)
    actor = get_current_user()
    can_view_sources = has_permission(actor, "source", ActionType.VIEW)
    can_view_research = can_view_sources and has_permission(actor, "aianalytics", ActionType.VIEW)
    if can_view_research:
        result["pipeline"] = await task_pipeline_outcome(
            raw,
            session=db,
            can_view_preview=has_permission(actor, "digestrun", ActionType.VIEW),
        )
    from app.jobs.progress import read_snapshot

    progress = read_snapshot(raw, getattr(job, "attempts", None))
    if progress is not None:
        if can_view_sources:
            await _scope_schedule_progress(db, progress, task.id)
            result["progress"] = progress
        else:
            # Keep useful aggregate status while hiding source identities.
            result["progress"] = {key: progress[key] for key in ("phase", "total", "completed", "updated_at")}
    if not can_view_research:
        return result
    from sqlalchemy import or_, tuple_

    # Pair IDs before pagination. Separate IN lists would authorize a
    # different source's analysis whenever both sources occur in the job.
    pairs: set[tuple[int, int]] = set()
    per_source = raw.get("per_source")
    for row in per_source[:100] if isinstance(per_source, list) else ():
        source_id = row.get("source_id") if isinstance(row, dict) else None
        if type(source_id) is not int or not 0 < source_id <= 2_147_483_647:
            continue
        candidates = row.get("analytics_ids")
        for value in candidates[:100] if isinstance(candidates, list) else ():
            if type(value) is int and 0 < value <= 2_147_483_647:
                pairs.add((value, source_id))
            if len(pairs) >= 100:
                break
        if len(pairs) >= 100:
            break
    if not pairs:
        return result
    rows = await (
        AIAnalytics.objects.filter(
            tuple_(AIAnalytics.id, AIAnalytics.source_id).in_(pairs),
            AIAnalytics.source.has(schedule_source_scope(current_tenant_id(), task.id)),
            or_(AIAnalytics.producer_job_id.is_(None), AIAnalytics.producer_job_id == job.id),
            session=db,
        )
        .order_by(AIAnalytics.id.desc())
        .limit(limit)
    )
    from app.services.ai.analysis_render import render_analysis

    tenant = current_tenant_id()
    for row in rows:
        summary = row.summary_data if isinstance(row.summary_data, dict) else {}
        rendered = render_analysis(summary)
        title = summary.get("analysis_title") or rendered.get("analysis_title")
        text = summary.get("summary") or summary.get("analysis_summary") or rendered.get("analysis_summary")
        entry: dict[str, Any] = {
            "id": row.id,
            "title": title[:200] if isinstance(title, str) else f"Analysis #{row.id}",
            "summary": text[:2_000] if isinstance(text, str) else None,
            "url": f"/analytics/{row.id}",
        }
        posts = rendered["post_evidence"]
        evidence = [
            item
            for item in posts
            if item.get("source_id", row.source_id) == row.source_id and item.get("tenant_id", tenant) == tenant
        ]
        links = rendered["original_links"]
        if len(evidence) != len(posts):
            # The renderer folds post URLs into original_links. On mixed
            # provenance, keep only links proved by a matching post.
            links = list(dict.fromkeys(item["permalink"] for item in evidence if item.get("permalink")))
        if links:
            entry["original_links"] = links[:20]
        if evidence:
            entry["post_evidence"] = [
                {
                    "external_id": item.get("external_id"),
                    "content_type": item.get("content_type"),
                    "permalink": item.get("permalink"),
                    "media_urls": item.get("media_urls", []),
                    "attachments": [
                        {
                            "type": att.get("type"),
                            "url": att.get("url"),
                            "status": att.get("status"),
                            **({"poster": att["poster"]} if att.get("poster") else {}),
                            **({"page": att["page"]} if att.get("page") else {}),
                        }
                        for att in item.get("attachments", [])
                    ],
                    **({"parent_permalink": item["parent_permalink"]} if item.get("parent_permalink") else {}),
                    **({"published_at": item["published_at"]} if item.get("published_at") else {}),
                    **({"author_name": item["author_name"]} if item.get("author_name") else {}),
                    **({"metrics": item["metrics"]} if item.get("metrics") else {}),
                    "source_id": row.source_id,
                }
                for item in evidence[:20]
            ]
        result["analyses"].append(entry)
    return result
