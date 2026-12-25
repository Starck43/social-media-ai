"""Resolve other analyses that still need a shared raw input."""

import json
from types import SimpleNamespace

from sqlalchemy import and_, literal, or_, select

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


def _reads_staged_source(source, task, payload):
    """Match explicit links and admitted plan snapshots without widening a private lane."""
    from app.jobs.source_activity import job_source_ids

    if source.lane_private and (task is None or task.id != source.owner_task_id):
        return False
    if task is None:
        return source.id in job_source_ids(payload, None, {}, {source.id})
    plan = (task.payload or {}).get("task_plan")
    if isinstance(plan, dict) and plan.get("source_scope") in ("selected", "all", "discovery"):
        snapshot = {**payload, "task_plan": plan}
        return source.id in job_source_ids(snapshot, None, {}, {source.id})
    return task.links_source or (not task.has_links and not source.lane_private)


def _window_hashes(dates, task_payload, payload):
    from app.utils.date_parsing import parse_date

    # Both handlers resolve the run window before reading any individual
    # source. A leftover source.params window cannot narrow their backlog.
    window = payload.get("cli_dates") or task_payload.get("cli_dates")
    if not isinstance(window, dict) or "staged_window" in payload:
        return dates.keys()
    start = parse_date(window.get("start_date"))
    end = parse_date(window.get("end_date"))
    return {
        digest
        for digest, day in dates.items()
        if day is None or ((start is None or day >= start) and (end is None or day <= end))
    }


async def historical_consumers(session, source_id, tenant_id, dates, current_fingerprint, pending, context_hashes):
    """Check storage once under the caller's source lock before reading issued schedules."""
    from app.core.tenant_context import current_tenant_id, is_bypass
    from app.jobs.source_activity import ACTIVE_JOB_STATUSES, SOURCE_JOB_TYPES, job_source_ids
    from app.models import AgentScenario, Job, Source
    from app.services.ai.scenario import linked_source_scenario
    from app.services.collection.source_deletion import _source_schedule, valid_source_row_id

    selected = current_tenant_id()
    if is_bypass() or not valid_source_row_id(selected) or not valid_source_row_id(tenant_id) or selected != tenant_id:
        # A platform bypass cannot stand in for a worker's selected workspace.
        pending.update(dates)
        return
    schedule = await _source_schedule(session, staged=True)
    if schedule is None:
        # Detached queued work may have relied on an old source default.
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
        return
    jobs = (
        await Job.objects.filter(
            session=session,
            tenant_id=tenant_id,
            status__in=list(ACTIVE_JOB_STATUSES),
            job_type__in=list(SOURCE_JOB_TYPES),
        )
        .values(Job.agent_task_id, Job.job_type, Job.payload)
        .limit(201)
        .rows()
    )
    if len(jobs) > 200:
        pending.update(dates)
        return

    queued_ids = {job.agent_task_id for job in jobs if job.agent_task_id is not None}
    query = select(
        schedule.id,
        schedule.job_type,
        schedule.is_active,
        schedule.payload,
        schedule.trigger_config,
        schedule.agent_scenario_id,
        schedule.sources.any().label("has_links"),
        schedule.sources.any((Source.id == source_id) & (Source.tenant_id == tenant_id)).label("links_source"),
    ).where(
        schedule.tenant_id == tenant_id,
        schedule.job_type.in_(("analyze", "collect")),
        or_(schedule.is_active.is_(True), schedule.id.in_(queued_ids)),
    )
    schedules = (await session.execute(query)).all()
    by_id = {task.id: task for task in schedules}
    if queued_ids - by_id.keys():
        pending.update(dates)
        return
    # A schedule is a future consumer in its own right. Each issued Job
    # may have a distinct window, even after the schedule has been paused.
    contexts = [(task, task.job_type, {}) for task in schedules if task.is_active]
    contexts.extend((by_id.get(job.agent_task_id), job.job_type, job.payload) for job in jobs)
    if not contexts:
        return
    source = (
        await Source.objects.filter(session=session, tenant_id=tenant_id, id=source_id)
        .values(
            Source.id,
            Source.lane_private,
            Source.owner_task_id,
        )
        .first_row()
    )
    if source is None:
        pending.update(dates)
        return
    analyses = []
    for task, kind, payload in contexts:
        if not isinstance(payload, dict) or (task is not None and not isinstance(task.payload, dict)):
            pending.update(dates)
            return
        task_payload = task.payload if task is not None else {}
        if "retry_of_job_id" in payload:
            # A detached replay uses frozen settings and may have a private
            # lane. Live links and defaults cannot prove its work complete.
            if source_id in job_source_ids(payload, None, {}, {source_id}):
                pending.update(dates)
                return
            continue
        if kind == "collect":
            inline = task_payload.get("analyze_inline")
            if not (payload.get("analyze_inline") if inline is None else inline):
                continue
        if not _reads_staged_source(source, task, payload):
            continue
        pin = task.agent_scenario_id if task is not None else None
        scenario_id = pin or task_payload.get("scenario_id") or payload.get("scenario_id")
        if scenario_id is not None and (type(scenario_id) is not int or not 0 < scenario_id <= 2_147_483_647):
            pending.update(dates)
            return
        analyses.append((task, payload, scenario_id))

    if not analyses:
        return
    scenario_ids = {sid for _, _, sid in analyses if sid is not None}
    scenarios = {
        row.id: row
        for row in await AgentScenario.objects.filter(session=session, tenant_id=tenant_id, id__in=list(scenario_ids))
    }
    if any(task is None and sid is None for task, _, sid in analyses):
        scenarios[None] = await linked_source_scenario(source_id, tenant_id, session=session)
    default = await AgentScenario.objects.get_default_scenario(tenant_id=tenant_id, session=session)
    for task, payload, scenario_id in analyses:
        task_payload = task.payload if task is not None else {}
        scenario = scenarios.get(scenario_id) if scenario_id is not None or task is None else None
        if scenario is None or not scenario.is_active:
            plan = task_payload.get("task_plan")
            if (task is not None and task.agent_scenario_id and scenario is None) or (
                isinstance(plan, dict) and plan.get("version") == 2
            ):
                pending.update(dates)
                return
            scenario = default
        if scenario is None:
            pending.update(dates)
            return
        try:
            fingerprint = analysis_fingerprint(
                scenario,
                trigger_config=task.trigger_config if task is not None else None,
                task_payload=task_payload,
                output_schema=compile_scenario_output(scenario).schema,
            )
        except Exception:
            pending.update(dates)
            return
        if fingerprint != current_fingerprint:
            eligible = _window_hashes(dates, task_payload, payload)
            force = task is None and bool(payload.get("force_reanalyze"))
            context_hashes.setdefault((fingerprint, None if force else scenario.id), set()).update(eligible)
