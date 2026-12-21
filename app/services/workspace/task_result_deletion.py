"""Task-scoped removal of result references and unshared stored content."""

from __future__ import annotations

from sqlalchemy import delete, or_, select

from app.core.database import async_session_maker
from app.models import AIAnalytics, BotAction, CollectedItem, Source
from app.models.notifications.digest_subscription import DigestSubscriptionBatch
from app.models.planner import TaskRun
from app.models.planner.execution_plan import TaskPlanBinding
from app.services.ai.analysis_render import render_analysis
from app.services.collection.source_deletion import legacy_source_storage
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


def authorized_result_sources(ref: dict, allowed: set[int]) -> set[int] | None:
    """Match the mutation's fail-closed source requirement for a saved result reference."""
    raw = ref.get("source_ids")
    if not isinstance(raw, list) or not raw or any(type(source_id) is not int for source_id in raw):
        return None
    sources = set(raw)
    return sources if sources.issubset(allowed) else None


async def _collect_shared_consumers(
    session,
    tenant_id: int,
    task_ids: set[int],
    own_runs: list[TaskRun],
    all_runs: list[TaskRun],
    kind: str,
    targets: set[int],
    stored: list,
    *,
    single_collected_delete: bool = False,
) -> set[int]:
    """Identify target IDs that are unattributed or still consumed outside the deleted scope."""
    other_runs = [run for run in all_runs if run.task_id not in task_ids]
    shared = {
        ref["id"]
        for run in other_runs
        for ref in result_references(run.result)
        if ref.get("kind") == kind and ref["id"] in targets
    }
    source_ids = {row.source_id for row in stored}
    if source_ids:
        # Source FK locks serialize against concurrent publication of new
        # canonical/legacy source bindings while checking shared consumers.
        await session.scalars(
            select(Source.id)
            .where(Source.tenant_id == tenant_id, Source.id.in_(source_ids))
            .order_by(Source.id)
            .with_for_update()
        )
        shared_sources = set(
            await session.scalars(
                select(TaskPlanBinding.source_id).where(
                    TaskPlanBinding.tenant_id == tenant_id,
                    TaskPlanBinding.task_id.not_in(task_ids),
                    TaskPlanBinding.source_id.in_(source_ids),
                )
            )
        )
        # A missing table alone never proves that legacy consumers are absent.
        if await legacy_source_storage(session):
            from app.models.scheduling.agent_task import agent_task_sources

            shared_sources.update(
                await session.scalars(
                    select(agent_task_sources.c.source_id).where(agent_task_sources.c.source_id.in_(source_ids))
                )
            )
    else:
        shared_sources = set()

    job_ids = {run.job_id for run in own_runs if type(run.job_id) is int}
    for row in stored:
        producer = row.producer_job_id if kind == "analysis" else row.run_id
        if producer is None or producer not in job_ids or row.source_id in shared_sources:
            shared.add(row.id)
    if any(run.status not in _TERMINAL for run in other_runs):
        shared.update(targets)

    if kind == "analysis":
        batches = await session.scalars(
            select(DigestSubscriptionBatch.analysis_ids).where(DigestSubscriptionBatch.tenant_id == tenant_id)
        )
        for analysis_ids in batches:
            if isinstance(analysis_ids, list):
                shared.update(aid for aid in analysis_ids if type(aid) is int and aid in targets)
        shared.update(await session.scalars(select(BotAction.analytics_id).where(BotAction.analytics_id.in_(targets))))
    elif source_ids:
        # Preserve raw rows needed by surviving analyses: for bulk deletion keep
        # any source with stored analysis; for single-post deletion preserve only
        # if another task's or unattributed analysis exists on that source.
        stmt = select(AIAnalytics.source_id).where(
            AIAnalytics.tenant_id == tenant_id, AIAnalytics.source_id.in_(source_ids)
        )
        if single_collected_delete:
            other_analysis_ids = {
                ref["id"]
                for run in other_runs
                for ref in result_references(run.result)
                if ref.get("kind") == "analysis"
            }
            filters = [AIAnalytics.producer_job_id.is_(None)]
            if job_ids:
                filters.append(AIAnalytics.producer_job_id.not_in(job_ids))
            if other_analysis_ids:
                filters.append(AIAnalytics.id.in_(other_analysis_ids))
            stmt = stmt.where(or_(*filters))
        analysis_sources = set(await session.scalars(stmt))
        shared.update(row.id for row in stored if row.source_id in analysis_sources)
    return shared


async def reclaim_task_artifacts(
    session,
    tenant_id: int,
    task_ids: set[int],
    own_runs: list[TaskRun],
    all_runs: list[TaskRun],
) -> None:
    """Physically delete unshared analysis and collected rows owned by deleted tasks."""
    job_ids = {run.job_id for run in own_runs if type(run.job_id) is int}
    # Reclaim analyses first so orphaned collected items on the same source can follow.
    for kind, model in (("analysis", AIAnalytics), ("collected", CollectedItem)):
        targets = {ref["id"] for run in own_runs for ref in result_references(run.result) if ref.get("kind") == kind}
        if job_ids:
            producer_col = AIAnalytics.producer_job_id if kind == "analysis" else CollectedItem.run_id
            targets.update(
                await session.scalars(select(model.id).where(model.tenant_id == tenant_id, producer_col.in_(job_ids)))
            )
        if not targets:
            continue
        stored = list(
            await session.scalars(
                select(model).where(model.tenant_id == tenant_id, model.id.in_(targets)).with_for_update()
            )
        )
        if not stored:
            continue
        shared = await _collect_shared_consumers(
            session,
            tenant_id,
            task_ids,
            own_runs,
            all_runs,
            kind,
            targets,
            stored,
        )
        disposable = {row.id for row in stored} - shared
        if disposable:
            await session.execute(delete(model).where(model.tenant_id == tenant_id, model.id.in_(disposable)))


async def _find_evidence_collected_item(
    session,
    tenant_id: int,
    own_runs: list[TaskRun],
    allowed_sources: set[int],
    job_ids: set[int],
    item_id: int,
) -> CollectedItem | None:
    """Resolve a single CollectedItem when linked through this task's analysis evidence."""
    row = await session.scalar(
        select(CollectedItem).where(CollectedItem.tenant_id == tenant_id, CollectedItem.id == item_id)
    )
    if row is None:
        return None
    if row.source_id not in allowed_sources:
        raise PermissionError("result_source_denied")
    if row.run_id in job_ids:
        return row
    analysis_ids = {
        ref["id"] for run in own_runs for ref in result_references(run.result) if ref.get("kind") == "analysis"
    }
    if not analysis_ids:
        return None
    analyses = await session.scalars(
        select(AIAnalytics).where(
            AIAnalytics.tenant_id == tenant_id,
            AIAnalytics.id.in_(analysis_ids),
            AIAnalytics.source_id == row.source_id,
        )
    )
    row_ext = str(row.external_id).strip() if getattr(row, "external_id", None) is not None else None
    for a_row in analyses:
        for ev in render_analysis(a_row.summary_data).get("post_evidence") or []:
            if not isinstance(ev, dict):
                continue
            if row.content_hash and ev.get("content_hash") == row.content_hash:
                return row
            if row_ext and ev.get("external_id") is not None and str(ev.get("external_id")).strip() == row_ext:
                return row
    return None


async def delete_task_results(task_id: int, kind: str, *, item_id: int | None = None) -> dict[str, int]:
    """Remove a task's visible terminal results (all or one item) without deleting shared consumers.

    Shared rows stay available to other tasks. Only artifact references are
    removed from this task; execution, deduplication and accounting receipts stay.
    Unshared collected rows are tombstoned to their content hash (see the
    collected branch below) instead of being physically deleted.
    """
    if kind not in {"analysis", "collected", "all"}:
        raise ValueError("unsupported_result_kind")
    if item_id is not None and (type(item_id) is not int or item_id <= 0):
        raise ValueError("invalid_item_id")
    if item_id is not None and kind == "all":
        raise ValueError("bulk_kind_rejects_item_id")
    # ``all`` is the scenario-results purge: conclusions first, then the
    # collected rows they referenced, so shared-consumer checks for the raw
    # rows observe the analyses already gone (same order as reclaim).
    kinds = ["analysis", "collected"] if kind == "all" else [kind]
    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        task = await task_service._task(session, task_id, identity, lock=True)
        if not await may_edit_plan(session, task, identity):
            raise PermissionError("task_update_denied")
        for sub_kind in kinds:
            resource = "aianalytics" if sub_kind == "analysis" else "collecteditem"
            if not all(_permits(identity, resource, action) for action in (ActionType.VIEW, ActionType.DELETE)):
                raise PermissionError("result_delete_denied")
        plan = await _task_plan_summary(session, identity, task)
        if kind == "collected" and item_id is None and not plan["is_collect_only"]:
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
        targets_by_kind: dict[str, set[int]] = {sub_kind: set() for sub_kind in kinds}
        sources_by_kind: dict[str, dict[int, set[int]]] = {sub_kind: {} for sub_kind in kinds}
        allowed_all_sources: set[int] = set()
        for run in own:
            allowed = await _run_allowed_sources(session, run, identity, cache)
            allowed_all_sources.update(allowed)
            for ref in result_references(run.result):
                if ref.get("kind") not in kinds:
                    continue
                sources = authorized_result_sources(ref, allowed)
                if sources is None:
                    raise PermissionError("result_source_denied")
                if item_id is None or ref["id"] == item_id:
                    targets_by_kind[ref["kind"]].add(ref["id"])
                    sources_by_kind[ref["kind"]].setdefault(ref["id"], set()).update(sources)

        job_ids = {run.job_id for run in own if type(run.job_id) is int}
        if item_id is not None and kind == "collected" and item_id not in targets_by_kind["collected"]:
            matched_row = await _find_evidence_collected_item(
                session, identity[0], own, allowed_all_sources, job_ids, item_id
            )
            if matched_row is not None:
                targets_by_kind["collected"].add(matched_row.id)
                sources_by_kind["collected"][matched_row.id] = {matched_row.source_id}

        if not any(targets_by_kind.values()):
            return {"removed": 0, "deleted": 0, "retained_shared": 0}

        totals = {"removed": 0, "deleted": 0, "retained_shared": 0}
        stored = []
        for sub_kind in kinds:
            targets = targets_by_kind[sub_kind]
            if not targets:
                continue
            model = AIAnalytics if sub_kind == "analysis" else CollectedItem
            kind_stored = list(
                await session.scalars(
                    select(model).where(model.tenant_id == identity[0], model.id.in_(targets)).with_for_update()
                )
            )
            if any(row.source_id not in sources_by_kind[sub_kind][row.id] for row in kind_stored):
                raise PermissionError("result_source_denied")
            if sub_kind == "collected":
                stored = kind_stored
            shared = await _collect_shared_consumers(
                session,
                identity[0],
                {task_id},
                own,
                runs,
                sub_kind,
                targets,
                kind_stored,
                single_collected_delete=(item_id is not None and kind == "collected"),
            )
            disposable = {row.id for row in kind_stored} - shared
            if disposable:
                if sub_kind == "analysis":
                    await session.execute(
                        delete(model).where(model.tenant_id == identity[0], model.id.in_(disposable))
                    )
                else:
                    # Tombstone, not a physical delete: keep only the identity
                    # and content hash so dedup (hashes_for_source) still
                    # excludes the item from the next collection/analysis run,
                    # while the text and payload are gone for good.
                    await session.execute(
                        CollectedItem.__table__.update()
                        .where(CollectedItem.tenant_id == identity[0], CollectedItem.id.in_(disposable))
                        .values(
                            text=None,
                            author=None,
                            metrics=None,
                            attachments=None,
                            permalink=None,
                            parent_external_id=None,
                            published_at=None,
                            media_type=None,
                            lane_id=None,
                            run_id=None,
                            selection_status="deleted",
                            selection_reason="results_deleted",
                            analyze_attempts=0,
                        )
                    )
                await session.flush()
            totals["removed"] += len(targets)
            totals["deleted"] += len(disposable)
            totals["retained_shared"] += len(targets & shared)

        exclusion = None
        if item_id is not None and kind == "collected":
            row_obj = stored[0] if stored else None
            exclusion = {
                "id": item_id,
                "source_id": row_obj.source_id if row_obj is not None else None,
                "content_hash": getattr(row_obj, "content_hash", None) if row_obj is not None else None,
                "external_id": (
                    str(row_obj.external_id)
                    if row_obj is not None and getattr(row_obj, "external_id", None) is not None
                    else None
                ),
            }

        for run in own:
            has_ref = any(
                ref.get("kind") in kinds and (item_id is None or ref.get("id") == item_id)
                for ref in result_references(run.result)
            )
            if not has_ref and exclusion is None:
                continue
            result = dict(run.result or {})
            if has_ref and isinstance(result.get("artifacts"), dict):
                result["artifacts"] = {
                    step: (
                        [
                            ref
                            for ref in refs
                            if not (
                                isinstance(ref, dict)
                                and ref.get("kind") in kinds
                                and (item_id is None or ref.get("id") == item_id)
                            )
                        ]
                        if isinstance(refs, list)
                        else refs
                    )
                    for step, refs in result["artifacts"].items()
                }
            if exclusion is not None:
                existing_excluded = list(result.get("excluded_collected") or [])
                if not any(isinstance(e, dict) and e.get("id") == item_id for e in existing_excluded):
                    existing_excluded.append(exclusion)
                    result["excluded_collected"] = existing_excluded
            run.result = result
        return totals
