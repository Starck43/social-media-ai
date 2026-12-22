"""Resolve other analyses that still need a shared raw input."""

import json
from datetime import timezone
from types import SimpleNamespace

from sqlalchemy import and_, literal, select, text

from app.core.pii import decrypt_pii
from app.integrations.catalog.task_capabilities import ResourceKind
from app.jobs.progress import current_claim
from app.models import CollectedItem
from app.models.planner import Task, TaskPlanRevision, TaskRun, TaskTrigger
from app.services.ai.analysis_context import analysis_fingerprint
from app.services.ai.scenario_schema import compile_scenario_output
from app.services.collection.source_deletion import legacy_source_storage
from app.services.execution_plan_contracts import parse_execution_plan
from app.services.task_parameters import parse_step_parameters
from app.services.task_run_operations import date_window
from app.services.task_run_social import pinned_scenario, select_read_rows, social_read_settings


async def needs_legacy_consumers(session):
    """Require the existing link and job seals plus an empty, locked schedule store."""
    if await legacy_source_storage(session):
        return True
    # A schedule with no source links can still target all sources. This
    # private rehearsal must prove no such writer can appear before commit.
    await session.execute(text("LOCK TABLE t101_hold.agent_tasks IN SHARE MODE"))
    if await session.scalar(text("SELECT EXISTS (SELECT FROM t101_hold.agent_tasks)")):
        raise RuntimeError("staged_schedule_guard_missing")
    return False


def _consumers(tenant_id):
    # Read both sides of admission in one statement. A pending run survives
    # edits, pauses and trigger removal with its own resource and time pins.
    schedules = (
        select(
            TaskPlanRevision.definition_encrypted,
            TaskTrigger.next_due_at,
            literal("scheduled"),
            literal(None),
            literal(None),
        )
        .select_from(TaskTrigger)
        .join(
            TaskPlanRevision,
            and_(
                TaskPlanRevision.tenant_id == TaskTrigger.tenant_id,
                TaskPlanRevision.task_id == TaskTrigger.task_id,
                TaskPlanRevision.revision == TaskTrigger.revision,
            ),
        )
        .join(Task, and_(Task.tenant_id == TaskTrigger.tenant_id, Task.id == TaskTrigger.task_id))
        .where(
            TaskTrigger.tenant_id == tenant_id,
            TaskTrigger.enabled.is_(True),
            Task.paused_at.is_(None),
            Task.status.not_in(("done", "cancelled")),
        )
    )
    runs = select(
        TaskRun.admitted_inputs_encrypted, TaskRun.effective_at, TaskRun.status, TaskRun.job_id, TaskRun.result
    ).where(TaskRun.tenant_id == tenant_id, TaskRun.status.in_(("pending", "running", "unknown")))
    return schedules.union_all(runs)


def _reads_source(plan, reader, snapshot, source_id):
    if reader.bindings:
        return any(b.name in reader.bindings and b.resource_id == source_id for b in plan.bindings)
    # All-authorized schedules resolve membership only at admission.
    if "resources" not in snapshot:
        return True
    return any(
        item["selection"]["kind"] == ResourceKind.SOCIAL_SOURCE and item["selection"]["resource_id"] == source_id
        for item in snapshot["resources"]
    )


def _in_window(row, reader, bounds):
    if bounds is None or (reader.operation == "social.collect" and row.content_type == "comment"):
        return True
    return row.published_at is not None and bounds[0] <= row.published_at.astimezone(timezone.utc).date() <= bounds[1]


async def _eligible(session, rows, plan, reader, effective_at):
    _, window, _, scope = social_read_settings(plan, reader, effective_at)
    bounds = date_window(window, effective_at) if window is not None else None
    candidates = [row for row in rows if _in_window(row, reader, bounds)]
    if scope is None or not candidates:
        return {row.content_hash for row in candidates}
    # A matching comment may keep a parent outside the submitted batch.
    # Include siblings for selection only. Never add them to the delete set.
    keys = {row.parent_external_id or row.external_id for row in candidates}
    peers = await session.scalars(
        select(CollectedItem).where(
            CollectedItem.tenant_id == rows[0].tenant_id,
            CollectedItem.source_id == rows[0].source_id,
            CollectedItem.external_id.in_(keys) | CollectedItem.parent_external_id.in_(keys),
        )
    )
    group = [row for row in peers if _in_window(row, reader, bounds)]
    selected = {row.id for row in select_read_rows(group, scope)}
    return {row.content_hash for row in candidates if row.id in selected}


async def canonical_consumers(session, rows, current_fingerprint):
    """Return pinned inputs and the exact analysis contexts still needing coverage."""
    tenant_id, source_id = rows[0].tenant_id, rows[0].source_id
    claim = current_claim()
    pending = set()
    contexts = {}
    for encrypted, effective_at, status, job_id, result in await session.execute(_consumers(tenant_id)):
        snapshot = json.loads(decrypt_pii(encrypted))
        plan = parse_execution_plan(json.dumps(snapshot["plan"]))
        if plan.dry_run:
            continue
        readers = {step.name: step for step in plan.steps if step.operation in ("social.cached", "social.collect")}
        for step in plan.steps:
            if step.operation != "social.analyze":
                continue
            eligible = set()
            for name in step.inputs["posts"]:
                reader = readers[name]
                if _reads_source(plan, reader, snapshot, source_id):
                    eligible.update(await _eligible(session, rows, plan, reader, effective_at))
            if not eligible:
                continue
            if status in ("running", "unknown"):
                # Another worker can have checkpointed these IDs before a
                # receipt appeared. It still has to load the raw rows.
                own_step = claim is not None and claim.tenant_id == tenant_id and claim.job_id == job_id
                state = (result or {}).get("steps", {}).get(step.name, {}).get("status")
                if not own_step or state not in ("started", "done"):
                    pending.update(eligible)
                    continue
                if state == "done":
                    continue
            context = SimpleNamespace(tenant_id=tenant_id, methodology=snapshot["methodology"])
            scenario = pinned_scenario(context, step)
            parameters = parse_step_parameters(step.operation, step.parameters)
            fingerprint = analysis_fingerprint(
                scenario, task_payload=parameters.targets, output_schema=compile_scenario_output(scenario).schema
            )
            if fingerprint != current_fingerprint:
                contexts.setdefault((fingerprint, scenario.id), set()).update(eligible)
    return pending, contexts
