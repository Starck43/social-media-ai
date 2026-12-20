"""Project canonical actions for one stored analysis; never infer ownership from a source."""

from sqlalchemy import select

from app.core.database import async_session_maker
from app.models.planner import TaskRun
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_execution_plans import _permits
from app.services.workspace.task_hub import may_edit_plan
from app.services.workspace.task_result_deletion import result_references
from app.services.workspace.task_results_view import _run_allowed_sources
from app.types import ActionType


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
            allowed = await _run_allowed_sources(session, run, identity, {})
            exact = any(
                ref.get("kind") == "analysis"
                and ref["id"] == analysis.id
                and isinstance(sources := ref.get("source_ids"), list)
                and all(type(sid) is int for sid in sources)
                and analysis.source_id in sources
                and set(sources).issubset(allowed)
                for ref in result_references(run.result)
            )
            if not exact:
                return None
            may_delete = _permits(identity, "aianalytics", ActionType.DELETE)
            if may_delete:
                unfinished = await session.scalar(
                    select(TaskRun.id)
                    .where(
                        TaskRun.tenant_id == identity[0],
                        TaskRun.task_id == task.id,
                        TaskRun.status.not_in(("done", "failed", "cancelled", "skipped")),
                    )
                    .limit(1)
                )
                may_delete = unfinished is None
            return {"task_id": task.id, "edit": task.status not in {"done", "cancelled"}, "delete": may_delete}
        except (PermissionError, PlannerUnavailable):
            return None
