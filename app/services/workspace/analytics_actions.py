"""Project canonical actions for one stored analysis; never infer ownership from a source."""

from sqlalchemy import select
from sqlalchemy.orm import load_only

from app.core.database import async_session_maker
from app.models.planner import TaskRun
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_execution_plans import _permits
from app.services.workspace.task_hub import may_edit_plan
from app.services.workspace.task_result_deletion import _TERMINAL, authorized_result_sources, result_references
from app.services.workspace.task_results_view import _run_allowed_sources
from app.types import ActionType


async def _can_delete_analysis(session, identity, task_id, selected_run, selected_sources, source_cache):
    if not _permits(identity, "aianalytics", ActionType.DELETE):
        return False
    # The POST reauthorizes analysis references on *all* own runs, before
    # filtering by item ID. A stale or inaccessible sibling must hide the
    # delete affordance without hiding an editable task for the selected row.
    runs = list(
        await session.scalars(
            select(TaskRun)
            .where(TaskRun.tenant_id == identity[0], TaskRun.task_id == task_id)
            .options(load_only(TaskRun.id, TaskRun.status, TaskRun.result, TaskRun.admitted_inputs_encrypted))
        )
    )
    if any(run.status not in _TERMINAL for run in runs):
        return False
    for run in runs:
        refs = [ref for ref in result_references(run.result) if ref.get("kind") == "analysis"]
        if not refs:
            continue
        allowed = (
            selected_sources
            if run.id == selected_run.id
            else await _run_allowed_sources(session, run, identity, source_cache)
        )
        if any(authorized_result_sources(ref, allowed) is None for ref in refs):
            return False
    return True


async def producing_task_actions(analysis):
    job_id = getattr(analysis, "producer_job_id", None)
    if type(job_id) is not int or job_id <= 0:
        return None  # Historical/shared row: a similar schedule is not a producing task.
    async with async_session_maker() as session, session.begin():
        try:
            identity = await task_service.action_actor(session, ActionType.VIEW)
            if identity[0] != analysis.tenant_id or not _permits(identity, "aianalytics", ActionType.VIEW):
                return None
            # job_id is unique on TaskRun and survives Job history pruning.
            run = await session.scalar(
                select(TaskRun).where(TaskRun.tenant_id == identity[0], TaskRun.job_id == job_id)
            )
            if run is None or not run.admitted_inputs_encrypted:
                return None
            task = await task_service._task(session, run.task_id, identity)
            if not await may_edit_plan(session, task, identity):
                return None
            source_cache = {}
            allowed = await _run_allowed_sources(session, run, identity, source_cache)
            exact = any(
                ref.get("kind") == "analysis"
                and ref["id"] == analysis.id
                and analysis.source_id in (authorized_result_sources(ref, allowed) or ())
                for ref in result_references(run.result)
            )
            if not exact:
                return None
            may_delete = await _can_delete_analysis(session, identity, task.id, run, allowed, source_cache)
            return {"task_id": task.id, "edit": task.status not in {"done", "cancelled"}, "delete": may_delete}
        except (PermissionError, PlannerUnavailable):
            return None
