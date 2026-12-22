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
    runs = select(TaskRun.admitted_inputs_encrypted, TaskRun.effective_at, TaskRun.status, TaskRun.id).where(
        TaskRun.tenant_id == tenant_id, TaskRun.status.in_(("pending", "running", "unknown"))
    )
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


async def _thread_rows(session, rows):
    # A matching comment may keep a parent outside the submitted batch.
    # Never lose a candidate with no external ID to a SQL NULL comparison.
    keys = {row.parent_external_id or row.external_id for row in rows} - {None}
    group = {row.id: row for row in rows}
    if keys:
        peers = await session.scalars(
            select(CollectedItem).where(
                CollectedItem.tenant_id == rows[0].tenant_id,
                CollectedItem.source_id == rows[0].source_id,
                CollectedItem.external_id.in_(keys) | CollectedItem.parent_external_id.in_(keys),
            )
        )
        group.update((row.id, row) for row in peers)
    return group.values()


def _eligible(rows, group, reader, window, scope, effective_at):
    bounds = date_window(window, effective_at) if window is not None else None
    candidates = [row for row in rows if _in_window(row, reader, bounds)]
    if scope is None or not candidates:
        return {row.content_hash for row in candidates}
    visible = [row for row in group if _in_window(row, reader, bounds)]
    selected = {row.id for row in select_read_rows(visible, scope)}
    return {row.content_hash for row in candidates if row.id in selected}


async def canonical_consumers(session, rows, current_fingerprint):
    """Return pinned inputs and the exact analysis contexts still needing coverage."""
    tenant_id, source_id = rows[0].tenant_id, rows[0].source_id
    claim = current_claim()
    own_run = None
    if claim is not None and claim.job_type == "task.execute":
        from app.services.task_run_worker import _locked_run

        # The same job ID can be reclaimed while a model response is in flight.
        own_run = await _locked_run(session, claim)
    group = None
    pending = set()
    contexts = {}
    for encrypted, effective_at, status, run_id in await session.execute(_consumers(tenant_id)):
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
                    _, window, _, scope = social_read_settings(plan, reader, effective_at)
                    if scope is not None and group is None:
                        group = await _thread_rows(session, rows)
                    eligible.update(_eligible(rows, group, reader, window, scope, effective_at))
            if not eligible:
                continue
            if status in ("running", "unknown"):
                # Another worker can have checkpointed these IDs before a
                # receipt appeared. It still has to load the raw rows.
                state = None
                if own_run is not None and own_run.id == run_id and own_run.tenant_id == tenant_id:
                    state = (own_run.result or {}).get("steps", {}).get(step.name, {}).get("status")
                if state not in ("started", "done"):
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
