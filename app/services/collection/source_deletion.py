"""Protect plan bindings, admitted inputs and retained evidence under the source lock."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models import SocialSource

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.managers.job_manager import JobManager
from app.tasks.schedule_storage import ScheduleRetired, require_retired_storage


@dataclass(frozen=True)
class TaskRef:
    """A task one deletion touched, by id and by the name the operator knows."""

    task_id: int
    name: str


class SourceDeleteScopeError(ValueError):
    """A source dependency could not be resolved safely in its tenant."""

    code = "source_task_scope_invalid"

    def __init__(self) -> None:
        super().__init__(self.code)


@dataclass(frozen=True)
class SourceDeleteBlocked:
    """The delete did not happen: these tasks still depend on the source.

    `active_tasks` are running readers, refused whatever else they link.
    `last_source_tasks` are paused tasks for which this is the only explicit
    source, refused because resuming them would widen their scope.
    """

    source_id: int
    name: str
    active_tasks: tuple[TaskRef, ...] = ()
    last_source_tasks: tuple[TaskRef, ...] = ()
    in_task_plan: bool = False
    hold: str | None = None
    plan_count: int = 0

    @property
    def reason(self) -> str:
        """Stable API reason, with active readers taking precedence."""
        if self.hold:
            return self.hold
        if self.in_task_plan:
            return "source_in_task_plan"
        return "source_in_active_task" if self.active_tasks else "source_is_last_task_source"

    @property
    def blocking_tasks(self) -> tuple[TaskRef, ...]:
        """Every task that refused the delete, active readers first."""
        seen: set[int] = set()
        blocking: list[TaskRef] = []
        for task in (*self.active_tasks, *self.last_source_tasks):
            if task.task_id in seen:
                continue
            seen.add(task.task_id)
            blocking.append(task)
        return tuple(blocking)


@dataclass(frozen=True)
class SourceDeletion:
    """What one source deletion did — the receipt the caller reports.

    `paused_tasks` stays at its empty default: the delete refuses a paused
    task's last source instead of pausing the task itself.
    """

    source_id: int
    name: str
    paused_tasks: tuple[TaskRef, ...] = ()


def plan_source_readers(tenant_id: int, source_ids: list[int]):
    """Protect current plans, pinned schedules and unfinished runs. Never expose private task IDs."""
    from app.models import SocialSource
    from app.models.planner import TaskPlanBinding, TaskPlanRevision, TaskRun, TaskTrigger

    binding = TaskPlanBinding

    def references(model, *conditions):
        return (
            select(model.task_id)
            .where(
                model.tenant_id == binding.tenant_id,
                model.task_id == binding.task_id,
                *conditions,
            )
            .exists()
        )

    # The composite binding FK is deferred. Recheck the source even
    # inside a transaction that has not yet validated both endpoints.
    query = (
        select(binding.source_id, binding.task_id)
        .join(SocialSource, SocialSource.id == binding.source_id)
        .where(
            SocialSource.tenant_id == tenant_id,
            binding.tenant_id == tenant_id,
            binding.source_id.in_(source_ids),
            or_(
                ~references(TaskPlanRevision, TaskPlanRevision.revision > binding.revision),
                references(TaskTrigger, TaskTrigger.revision == binding.revision),
                references(
                    TaskRun, TaskRun.revision == binding.revision, TaskRun.status.in_(("pending", "running", "unknown"))
                ),
            ),
        )
    )
    # An owner is a dependency even before its first plan; reveal only source IDs.
    owned = select(SocialSource.id, SocialSource.owner_card_id).where(
        SocialSource.tenant_id == tenant_id, SocialSource.id.in_(source_ids), SocialSource.owner_card_id.is_not(None)
    )
    return query.union(owned)


@asynccontextmanager
async def verified_source_contraction(session: AsyncSession):
    """Witness both empty tables under exclusive locks for this private savepoint."""
    from sqlalchemy import text

    from app.core.config import settings
    from app.tasks.maintenance import check_guards

    savepoint = session.get_nested_transaction()
    if (
        settings.DB_SCHEMA != "t12_drill"
        or savepoint is None
        or not await session.scalar(
            text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''")
        )
    ):
        raise SourceDeleteScopeError()
    await session.execute(
        text("LOCK TABLE t12_drill.agent_tasks, t12_drill.agent_task_sources IN ACCESS EXCLUSIVE MODE")
    )
    if not await check_guards(session) or not await session.scalar(
        text(
            """
        SELECT EXISTS (
            SELECT FROM pg_constraint
            WHERE conrelid = 't12_drill.agent_task_sources'::regclass
              AND conname = 't101_no_links' AND contype = 'c' AND convalidated
              AND pg_get_expr(conbin, conrelid) = 'false'
        ) AND NOT EXISTS (SELECT FROM t12_drill.agent_task_sources)
          AND NOT EXISTS (SELECT FROM t12_drill.agent_tasks)
    """
        )
    ):
        raise SourceDeleteScopeError()
    if verified_source_contraction in session.info:
        raise SourceDeleteScopeError()
    tasks, links = (
        await session.execute(
            text(
                """
        SELECT 't12_drill.agent_tasks'::regclass::oid, 't12_drill.agent_task_sources'::regclass::oid
    """
            )
        )
    ).one()
    session.info[verified_source_contraction] = (savepoint, tasks, links)
    try:
        yield
    finally:
        session.info.pop(verified_source_contraction, None)


async def _check_source_storage(session: AsyncSession, *, staged: bool = False):
    """Resolve the model only for an intact store. Retirement requires both source seals."""
    from sqlalchemy import text

    from app.core.config import settings

    await require_retired_storage(session, allow_parked=True)
    if settings.DB_SCHEMA != "t12_drill":
        return

    # The physical rehearsal must have witnessed the link seal before DROP.
    # The parked rehearsal instead holds the original relation through deletion.
    await session.execute(text("LOCK TABLE t12_drill.social_sources IN ACCESS SHARE MODE"))
    if not await session.scalar(
        text(
            """
        SELECT EXISTS (SELECT FROM pg_constraint
          WHERE conrelid = 't12_drill.social_sources'::regclass AND conname = 't101_no_owner'
            AND contype = 'c' AND convalidated AND pg_get_expr(conbin, conrelid) = '(owner_task_id IS NULL)')
    """
        )
    ):
        raise SourceDeleteScopeError()
    proof = session.info.get(verified_source_contraction)
    if proof is not None:
        point, tasks, links = proof
        if point is not session.get_nested_transaction() or not point.is_active:
            raise SourceDeleteScopeError()
        # Renaming either table preserves its OID, even outside the expected parking schema.
        if await session.scalar(
            text("SELECT EXISTS (SELECT FROM pg_class WHERE oid IN (:tasks, :links))"),
            {"tasks": tasks, "links": links},
        ):
            raise SourceDeleteScopeError()
        return None
    if not await session.scalar(text("SELECT to_regclass('t101_hold.agent_task_sources') IS NOT NULL")):
        raise SourceDeleteScopeError()
    await session.execute(text("LOCK TABLE t101_hold.agent_task_sources IN ACCESS SHARE MODE"))
    if not await session.scalar(
        text(
            """
        SELECT EXISTS (SELECT FROM pg_constraint
          WHERE conrelid = 't101_hold.agent_task_sources'::regclass AND conname = 't101_no_links'
            AND contype = 'c' AND convalidated AND pg_get_expr(conbin, conrelid) = 'false')
    """
        )
    ):
        raise SourceDeleteScopeError()
    if staged:
        # An unlinked schedule can consume every active source. Keep the parked
        # store empty through the caller's deletion and commit.
        await session.execute(text("LOCK TABLE t101_hold.agent_tasks IN SHARE MODE"))
        if await session.scalar(text("SELECT EXISTS (SELECT FROM t101_hold.agent_tasks)")):
            raise RuntimeError("staged_schedule_guard_missing")
    return None


async def shared_result_sources(
    session: AsyncSession, tenant_id: int, source_ids: set[int], task_ids: set[int]
) -> set[int]:
    """Retain private history, unverifiable sources and bindings outside the deleting tasks."""
    from app.models import SocialSource
    from app.models.planner import TaskPlanBinding

    # The source FK locks serialize publication of new bindings. Keep the
    # following reads on a fresh statement snapshot after any waiting writer.
    locked = await session.execute(
        select(SocialSource.id, SocialSource.lane_private)
        .where(SocialSource.tenant_id == tenant_id, SocialSource.id.in_(source_ids))
        .order_by(SocialSource.id)
        .with_for_update()
    )
    shared = source_ids - {row.id for row in locked if not row.lane_private}
    # Check every revision, including old runs whose references were compacted.
    shared.update(
        await session.scalars(
            select(TaskPlanBinding.source_id).where(
                TaskPlanBinding.tenant_id == tenant_id,
                TaskPlanBinding.task_id.not_in(task_ids),
                TaskPlanBinding.source_id.in_(source_ids),
            )
        )
    )
    await _check_source_storage(session)
    return shared


def _require_reader_scope(tenant_id: int, source_ids: list[int]) -> None:
    from app.core.tenant_context import current_tenant_id, is_bypass

    selected = current_tenant_id()
    if (
        is_bypass()
        or not valid_source_row_id(selected)
        or not valid_source_row_id(tenant_id)
        or selected != tenant_id
        or not all(map(valid_source_row_id, source_ids))
    ):
        raise SourceDeleteScopeError()


async def current_source_reader_keys(session: AsyncSession, tenant_id: int, source_ids: list[int]):
    _require_reader_scope(tenant_id, source_ids)
    await _check_source_storage(session)
    plans = plan_source_readers(tenant_id, source_ids).subquery()
    return select(plans.c.source_id, plans.c.task_id.label("reader_id")).subquery()


async def source_delete_readers(session: AsyncSession, tenant_id: int, source_ids: list[int], *, count_usage=False):
    """Read blockers, plan counts and optional usage under the same storage check."""
    _require_reader_scope(tenant_id, source_ids)
    await _check_source_storage(session)
    in_plan = await plan_source_counts(session, tenant_id, source_ids)
    return None, in_plan, in_plan if count_usage else {}


def schedule_source_scope(tenant_id: int, task_id: int, *, source=None):
    """Keep inactive shared history. A private lane needs its exact schedule owner."""
    if source is None:
        from app.models import SocialSource

        source = SocialSource
    return (source.tenant_id == tenant_id) & or_(
        source.lane_private.is_(False) & source.owner_task_id.is_(None), source.owner_task_id == task_id
    )


async def schedule_has_sources(session: AsyncSession, schedule) -> bool:
    """A stale alias cannot establish custody or absence of readers."""
    raise ScheduleRetired("retired_schedule_reference")


@dataclass(frozen=True)
class ScheduleLanePreview:
    """Detached planner inputs. No provider access occurs inside the read transaction."""

    id: int
    tenant_id: int
    name: str
    job_type: str
    payload: dict
    sources: tuple
    workspace_sources: tuple


async def operator_lane_preview(
    task_id: int, tenant_id: int | None, *, import_platform: str | None = None
) -> ScheduleLanePreview:
    from app.core.permissions import require_operator_scope

    require_operator_scope()
    raise ScheduleRetired("retired_schedule_reference")


async def source_schedule_readers(
    session: AsyncSession, tenant_id: int, source_id: int, *, source_is_active: bool, with_readiness: bool = False
):
    """Read historical labels for analytics, or schedules for detail, within the caller's transaction."""
    _require_reader_scope(tenant_id, [source_id])
    await _check_source_storage(session)
    return []


def _reader_counts(readers):
    return select(readers.c.source_id, func.count()).group_by(readers.c.source_id)


async def plan_source_counts(session: AsyncSession, tenant_id: int, source_ids: list[int]) -> dict[int, int]:
    readers = plan_source_readers(tenant_id, source_ids).subquery()
    return dict((await session.execute(_reader_counts(readers))).all())


async def plan_source_ids(session: AsyncSession, tenant_id: int, source_ids: list[int]) -> set[int]:
    return set(await plan_source_counts(session, tenant_id, source_ids))


@dataclass(frozen=True)
class _Candidate:
    source: SocialSource
    links: tuple[tuple[int, int | None], ...]
    owner: int | None


async def delete_source(
    session: AsyncSession, *, source_id: int, tenant_id: int
) -> SourceDeletion | SourceDeleteBlocked | None:
    """Existing service/API contract. Interactive surfaces must use reviewed_source_delete."""
    await _admit(session, source_id, tenant_id)
    result = await _inspect_source(session, source_id=source_id, tenant_id=tenant_id)
    if not isinstance(result, _Candidate):
        return result
    return await _remove(session, result)


def valid_source_row_id(value: object) -> bool:
    """SocialSource and workspace keys are positive PostgreSQL integers."""
    return type(value) is int and 0 < value <= 2_147_483_647


async def _admit(session: AsyncSession, source_id: int, tenant_id: int):
    if not valid_source_row_id(source_id) or not valid_source_row_id(tenant_id):
        raise ValueError("source_scope_invalid")
    # Keep the plan holder and workspace ahead of any membership, source or task locks.
    await JobManager.lock_source_admission(session, tenant_id)


async def _locked_source_links(
    session: AsyncSession, source: SocialSource
) -> tuple[tuple[int, int | None], ...] | SourceDeleteBlocked:
    """Check historical readers only while their store exists, under the source lock."""
    await _check_source_storage(session)
    if source.owner_task_id is not None:
        raise SourceDeleteScopeError()
    return ()


async def _inspect_source(
    session: AsyncSession, *, source_id: int, tenant_id: int
) -> _Candidate | SourceDeleteBlocked | None:
    """Under the admission gate, lock the source and its linked readers in that order. Never write here."""
    from app.models import SocialSource

    source = (
        await session.execute(
            select(SocialSource)
            .where(SocialSource.id == source_id, SocialSource.tenant_id == tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if source is None:
        return None

    links = await _locked_source_links(session, source)
    if isinstance(links, SourceDeleteBlocked):
        return links
    plan_count = (await plan_source_counts(session, tenant_id, [source_id])).get(source_id, 0)
    if plan_count:
        return SourceDeleteBlocked(source_id, source.name, in_task_plan=True, plan_count=plan_count)
    if source.lane_private and source.owner_task_id is None:
        return SourceDeleteBlocked(source_id, source.name, hold="source_quarantined")
    from app.jobs.source_activity import job_source_ids

    jobs, readers, active_sources = await JobManager._source_activity_context(session, tenant_id)
    if any(source_id in job_source_ids(job.payload, job.agent_task_id, readers, active_sources) for job in jobs):
        return SourceDeleteBlocked(source_id, source.name, hold="source_in_job")
    if await _retained(session, tenant_id, source_id):
        return SourceDeleteBlocked(source_id, source.name, hold="source_retained_evidence")
    return _Candidate(source, links, source.owner_task_id)


async def _remove(session: AsyncSession, candidate: _Candidate) -> SourceDeletion:
    source = candidate.source
    source_id = source.id
    name = source.name
    # The row goes; `sources.analytics` and the m2m rows are `passive_deletes`,
    # so PostgreSQL removes them by FK cascade rather than the ORM loading them.
    await session.delete(source)
    await session.flush()

    return SourceDeletion(source_id=source_id, name=name)


async def _retained(session: AsyncSession, tenant: int, source_id: int) -> bool:
    """FK SET NULL alone cannot preserve a cited result's read-time authorization."""
    import json

    from sqlalchemy import cast
    from sqlalchemy.dialects.postgresql import JSONB, JSONPATH

    from app.core.pii import PIIError, decrypt_pii
    from app.integrations.catalog.task_capabilities import ResourceKind
    from app.models import AIAnalytics, BotAction
    from app.models.notifications.digest_subscription import DigestSubscriptionBatch
    from app.models.planner import TaskPlanBinding, TaskRun
    from app.services.task_execution_plans import admitted_selection

    # Active all-active/picker runs can have a frozen source with no binding FK.
    admissions = await session.scalars(
        select(TaskRun.admitted_inputs_encrypted).where(
            TaskRun.tenant_id == tenant, TaskRun.status.in_(("pending", "running", "unknown"))
        )
    )
    for data in admissions:
        try:
            snapshot = json.loads(decrypt_pii(data))
            resources = snapshot.get("resources", [])
            if not isinstance(resources, list):
                return True
            for item in resources:
                selection = admitted_selection(item["selection"])
                if selection.kind == ResourceKind.SOCIAL_SOURCE and selection.resource_id == source_id:
                    return True
        except (PIIError, ValueError, TypeError, KeyError, AttributeError):
            return True

    # Test stored artifacts in PostgreSQL, not by bringing all tenant history
    # (or encrypted provider inputs for completed runs) into the application.
    def artifact_ids(path):
        return func.jsonb_path_query_array(cast(TaskRun.result, JSONB), cast(path, JSONPATH), type_=JSONB)

    linked_run = (
        select(TaskPlanBinding.task_id)
        .where(
            TaskPlanBinding.tenant_id == tenant,
            TaskPlanBinding.task_id == TaskRun.task_id,
            TaskPlanBinding.revision == TaskRun.revision,
            TaskPlanBinding.source_id == source_id,
        )
        .exists()
    )
    analysis = select(AIAnalytics.id).where(AIAnalytics.tenant_id == tenant, AIAnalytics.source_id == source_id)
    cited_analysis = (
        analysis.where(
            artifact_ids('$.artifacts.*[*] ? (@.kind == "analysis").id').contains(
                func.jsonb_build_array(AIAnalytics.id, type_=JSONB)
            )
        )
        .correlate(TaskRun)
        .exists()
    )
    run = select(TaskRun.id).where(
        TaskRun.tenant_id == tenant,
        or_(linked_run, artifact_ids("$.artifacts.*[*].source_ids[*]").contains([source_id]), cited_analysis),
    )
    action = select(BotAction.id).where(
        BotAction.tenant_id == tenant, or_(BotAction.source_id == source_id, BotAction.analytics_id.in_(analysis))
    )
    batch = select(DigestSubscriptionBatch.id).where(
        DigestSubscriptionBatch.tenant_id == tenant,
        analysis.where(
            cast(DigestSubscriptionBatch.analysis_ids, JSONB).contains(
                func.jsonb_build_array(AIAnalytics.id, type_=JSONB)
            )
        )
        .correlate(DigestSubscriptionBatch)
        .exists(),
    )
    return bool(await session.scalar(select(or_(run.exists(), action.exists(), batch.exists()))))
