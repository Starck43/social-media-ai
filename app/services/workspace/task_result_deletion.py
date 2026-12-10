"""Task-scoped removal of result references and unshared stored content."""

from __future__ import annotations

from sqlalchemy import delete, select

from app.core.database import async_session_maker
from app.models import AIAnalytics, BotAction, CollectedItem, Source
from app.models.planner import TaskRun
from app.models.planner.execution_plan import TaskPlanBinding
from app.models.scheduling.agent_task import agent_task_sources
from app.services.planner.canonical_tasks import task_service
from app.services.task_execution_plans import _permits
from app.services.workspace.task_hub import may_edit_plan
from app.services.workspace.task_results_view import _run_allowed_sources, _task_plan_summary
from app.types import ActionType

_TERMINAL = {"done", "failed", "cancelled", "skipped"}


def result_references(result: dict | None):
    """Yield only well-formed content references; receipts are not content ownership."""
    artifacts = result.get("artifacts") if isinstance(result, dict) else None
    if not isinstance(artifacts, dict):
        return
    for references in artifacts.values():
        if isinstance(references, list):
            for ref in references:
                if isinstance(ref, dict) and type(ref.get("id")) is int:
                    yield ref


async def delete_task_results(task_id: int, kind: str) -> dict[str, int]:
    """Remove a task's visible terminal results without deleting shared consumers.

    Shared rows stay available to other tasks. Only artifact references are
    removed from this task; execution, deduplication and accounting receipts stay.
    """
    if kind not in {"analysis", "collected"}:
        raise ValueError("unsupported_result_kind")
    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        task = await task_service._task(session, task_id, identity, lock=True)
        if not await may_edit_plan(session, task, identity):
            raise PermissionError("task_update_denied")
        resource = "aianalytics" if kind == "analysis" else "collecteditem"
        if not all(_permits(identity, resource, action) for action in (ActionType.VIEW, ActionType.DELETE)):
            raise PermissionError("result_delete_denied")
        plan = await _task_plan_summary(session, identity, task)
        if kind == "collected" and not plan["is_collect_only"]:
            raise ValueError("collection_only_required")

        runs = list(
            await session.scalars(
                select(TaskRun).where(TaskRun.tenant_id == identity[0]).order_by(TaskRun.id).with_for_update()
            )
        )
        own = [run for run in runs if run.task_id == task_id]
        if any(run.status not in _TERMINAL for run in own):
            raise ValueError("task_has_unfinished_runs")
        cache = {}
        targets: set[int] = set()
        target_sources: dict[int, set[int]] = {}
        for run in own:
            allowed = await _run_allowed_sources(session, run, identity, cache)
            for ref in result_references(run.result):
                if ref.get("kind") != kind:
                    continue
                sources = ref.get("source_ids")
                if (
                    not isinstance(sources, list)
                    or not sources
                    or any(type(sid) is not int for sid in sources)
                    or not set(sources).issubset(allowed)
                ):
                    raise PermissionError("result_source_denied")
                targets.add(ref["id"])
                target_sources.setdefault(ref["id"], set()).update(sources)
        shared = {
            ref["id"]
            for run in runs
            if run.task_id != task_id
            for ref in result_references(run.result)
            if ref.get("kind") == kind and ref["id"] in targets
        }
        model = AIAnalytics if kind == "analysis" else CollectedItem
        stored = list(
            await session.scalars(
                select(model).where(model.tenant_id == identity[0], model.id.in_(targets)).with_for_update()
            )
        )
        source_ids = {row.source_id for row in stored}
        # Source FK locks serialize against concurrent publication of new
        # canonical/legacy source bindings while checking shared consumers.
        await session.scalars(
            select(Source.id)
            .where(Source.tenant_id == identity[0], Source.id.in_(source_ids))
            .order_by(Source.id)
            .with_for_update()
        )
        shared_sources = set(
            await session.scalars(
                select(TaskPlanBinding.source_id).where(
                    TaskPlanBinding.tenant_id == identity[0],
                    TaskPlanBinding.task_id != task_id,
                    TaskPlanBinding.source_id.in_(source_ids),
                )
            )
        )
        shared_sources.update(
            await session.scalars(
                select(agent_task_sources.c.source_id).where(agent_task_sources.c.source_id.in_(source_ids))
            )
        )
        job_ids = {run.job_id for run in own if type(run.job_id) is int}
        for row in stored:
            producer = row.producer_job_id if kind == "analysis" else row.run_id
            if producer is None or producer not in job_ids or row.source_id in shared_sources:
                shared.add(row.id)
        if any(row.source_id not in target_sources[row.id] for row in stored):
            raise PermissionError("result_source_denied")
        if any(run.status not in _TERMINAL for run in runs if run.task_id != task_id):
            shared.update(targets)
        if kind == "analysis":
            from app.models.notifications.digest_subscription import DigestSubscriptionBatch

            batches = await session.scalars(
                select(DigestSubscriptionBatch.analysis_ids).where(DigestSubscriptionBatch.tenant_id == identity[0])
            )
            for analysis_ids in batches:
                if isinstance(analysis_ids, list):
                    shared.update(aid for aid in analysis_ids if type(aid) is int and aid in targets)
            shared.update(
                await session.scalars(select(BotAction.analytics_id).where(BotAction.analytics_id.in_(targets)))
            )
        else:
            # Analyses can embed raw evidence without a collected artifact ref.
            # Keep raw rows for any source that still has stored analysis.
            source_ids = {row.source_id for row in stored}
            analysis_sources = set(
                await session.scalars(
                    select(AIAnalytics.source_id).where(
                        AIAnalytics.tenant_id == identity[0], AIAnalytics.source_id.in_(source_ids)
                    )
                )
            )
            shared.update(row.id for row in stored if row.source_id in analysis_sources)
        disposable = {row.id for row in stored} - shared
        if disposable:
            await session.execute(delete(model).where(model.tenant_id == identity[0], model.id.in_(disposable)))
        for run in own:
            if not any(ref.get("kind") == kind for ref in result_references(run.result)):
                continue
            result = dict(run.result)
            result["artifacts"] = {
                step: (
                    [ref for ref in refs if not (isinstance(ref, dict) and ref.get("kind") == kind)]
                    if isinstance(refs, list)
                    else refs
                )
                for step, refs in result["artifacts"].items()
            }
            run.result = result
        return {"removed": len(targets), "deleted": len(disposable), "retained_shared": len(targets & shared)}
