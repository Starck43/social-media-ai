"""Resolve other analyses that still need a shared raw input."""

import json
from types import SimpleNamespace

from sqlalchemy import and_, literal, select

from app.core.pii import PIIError, decrypt_pii
from app.integrations.catalog.task_capabilities import ResourceKind
from app.jobs.progress import current_claim
from app.models import CollectedItem
from app.models.planner import Task, TaskPlanRevision, TaskRun, TaskTrigger
from app.services.ai.analysis_context import analysis_fingerprint
from app.services.ai.scenario_schema import compile_scenario_output
from app.services.execution_plan_contracts import parse_execution_plan
from app.services.task_parameters import parse_step_parameters
from app.services.task_run_social import pinned_scenario, select_read_rows, social_read_settings, social_window_bounds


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


def _reader_sources(plan, reader, admitted_ids):
    if not reader.bindings:
        return admitted_ids
    names = set(reader.bindings)
    bound = {binding.resource_id for binding in plan.bindings if binding.name in names}
    if admitted_ids is not None and not bound.issubset(admitted_ids):
        raise ValueError("missing_source_selection")
    return bound


def _admitted_sources(snapshot):
    ids = set()
    for item in snapshot["resources"]:
        selection = item["selection"]
        if selection["kind"] == ResourceKind.SOCIAL_SOURCE:
            source_id = selection["resource_id"]
            if type(source_id) is not int or source_id <= 0:
                raise ValueError("invalid_source_selection")
            ids.add(source_id)
    return ids


def source_work(plan, snapshot):
    """Map each admitted social source to the operations that actually consume it."""
    if plan.dry_run:
        return {}
    ids = _admitted_sources(snapshot)
    analyzed = {name for step in plan.steps if step.operation == "social.analyze" for name in step.inputs["posts"]}
    work = {}
    for reader in plan.steps:
        if reader.operation not in ("social.cached", "social.collect"):
            continue
        for source_id in _reader_sources(plan, reader, ids):
            if reader.operation == "social.collect":
                work.setdefault(source_id, set()).add("collect")
            if reader.name in analyzed:
                work.setdefault(source_id, set()).add("analyze")
    return work


async def active_source_jobs(session, tenant_id, jobs, requested):
    """Resolve only the admitted source set. A newer revision cannot change an active Job."""
    from app.jobs.source_activity import ACTIVE_JOB_STATUSES, SOURCE_JOB_TYPES

    by_id = {job.id: job for job in jobs}
    query = select(TaskRun.id, TaskRun.job_id, TaskRun.principal_id, TaskRun.admitted_inputs_encrypted).where(
        TaskRun.tenant_id == tenant_id,
        TaskRun.status.in_(ACTIVE_JOB_STATUSES),
        TaskRun.job_id.in_(by_id),
    )
    busy = {}
    for run_id, job_id, principal, encrypted in await session.execute(query):
        job = by_id.pop(job_id)
        try:
            if not encrypted or run_id != job.task_run_id or not principal or principal != job.initiated_by_user_id:
                raise ValueError("missing_admission")
            snapshot = json.loads(decrypt_pii(encrypted))
            plan = parse_execution_plan(json.dumps(snapshot["plan"]))
            work = source_work(plan, snapshot)
            for source_id in requested & work.keys():
                for kind in work[source_id]:
                    busy.setdefault(kind, job)
        except (PIIError, ValueError, TypeError, KeyError, AttributeError):
            # A disputed live pair cannot prove any requested source free.
            return dict.fromkeys(SOURCE_JOB_TYPES, job)
        if busy.keys() == SOURCE_JOB_TYPES:
            return busy
    if by_id:
        # The Job finished between statements or lost its receipt. Recheck
        # on the next request instead of granting an overlapping admission.
        return dict.fromkeys(SOURCE_JOB_TYPES, next(iter(by_id.values())))
    return busy


def _in_window(row, reader, bounds):
    if bounds is None or (reader.operation == "social.collect" and row.content_type == "comment"):
        return True
    return row.published_at is not None and bounds[0] <= row.published_at < bounds[1]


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


def _eligible(rows, group, reader, bounds, scope):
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
        # Dynamic schedules have no admitted set until the occurrence starts.
        ids = _admitted_sources(snapshot) if "resources" in snapshot else None
        readers = {step.name: step for step in plan.steps if step.operation in ("social.cached", "social.collect")}
        for step in plan.steps:
            if step.operation != "social.analyze":
                continue
            eligible = set()
            for name in step.inputs["posts"]:
                reader = readers[name]
                selected = _reader_sources(plan, reader, ids)
                if selected is None or source_id in selected:
                    _, window, _, scope = social_read_settings(plan, reader, effective_at)
                    if scope is not None and group is None:
                        group = await _thread_rows(session, rows)
                    bounds = social_window_bounds(plan, window, effective_at)
                    eligible.update(_eligible(rows, group, reader, bounds, scope))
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


async def historical_consumers(session, source_id, tenant_id, dates, current_fingerprint, pending, context_hashes):
    """Check storage once under the caller's source lock before reading issued schedules."""
    from app.core.tenant_context import current_tenant_id, is_bypass
    from app.jobs.source_activity import ACTIVE_JOB_STATUSES, SOURCE_JOB_TYPES
    from app.models import Job
    from app.services.collection.source_deletion import _check_source_storage, valid_source_row_id

    selected = current_tenant_id()
    if is_bypass() or not valid_source_row_id(selected) or not valid_source_row_id(tenant_id) or selected != tenant_id:
        # A platform bypass cannot stand in for a worker's selected workspace.
        pending.update(dates)
        return
    await _check_source_storage(session, staged=True)
    # Keep detached queued work that may have relied on an earlier source default.
    if await session.scalar(
        select(Job.id)
        .where(
            Job.tenant_id == tenant_id,
            Job.status.in_(ACTIVE_JOB_STATUSES),
            Job.job_type.in_(SOURCE_JOB_TYPES),
        )
        .limit(1)
    ):
        pending.update(dates)
