"""Delete a workspace source without widening the scope of the tasks using it.

A task that names its sources keeps them in the `agent_task_sources` m2m, and
an *empty* link set is not "no sources": `_resolve_sources` reads it as "all
active workspace sources". Deleting the last selected source therefore used to
turn a deliberately narrow task into a run over every source of the workspace —
the opposite of what the operator asked for.

This module is the single delete path for a workspace source, so the rule is
the same for the web, API, CLI and agent. A source an *active* task still
reads is not deleted at all: the operator removes it inside that task, where
the scope is visible, and the receipt names the tasks standing in the way. The
same holds for the last explicitly linked source of an *inactive* task: a
resume would otherwise silently widen the task, so the delete waits until the
operator rebinds that task or removes it. An inactive task that keeps at least
one accessible local link never blocks a delete. Canonical plans, pinned schedules
and unfinished runs are checked separately without exposing task IDs.

The caller owns the transaction and the permission check.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models import SocialSource

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.managers.job_manager import JobManager
from app.tasks.schedule_storage import ScheduleRetired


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
    if not await check_guards(session) or not await session.scalar(text("""
        SELECT EXISTS (
            SELECT FROM pg_constraint
            WHERE conrelid = 't12_drill.agent_task_sources'::regclass
              AND conname = 't101_no_links' AND contype = 'c' AND convalidated
              AND pg_get_expr(conbin, conrelid) = 'false'
        ) AND NOT EXISTS (SELECT FROM t12_drill.agent_task_sources)
          AND NOT EXISTS (SELECT FROM t12_drill.agent_tasks)
    """)):
        raise SourceDeleteScopeError()
    if verified_source_contraction in session.info:
        raise SourceDeleteScopeError()
    tasks, links = (await session.execute(text("""
        SELECT 't12_drill.agent_tasks'::regclass::oid, 't12_drill.agent_task_sources'::regclass::oid
    """))).one()
    session.info[verified_source_contraction] = (savepoint, tasks, links)
    try:
        yield
    finally:
        session.info.pop(verified_source_contraction, None)


async def _source_schedule(session: AsyncSession, *, staged: bool = False):
    """Resolve the model only for an intact store. Retirement requires both source seals."""
    from sqlalchemy import text

    from app.core.config import settings

    try:
        return await JobManager._schedule_model(session)
    except ScheduleRetired:
        if settings.DB_SCHEMA != "t12_drill":
            return None

    # The physical rehearsal must have witnessed the link seal before DROP.
    # The parked rehearsal instead holds the original relation through deletion.
    await session.execute(text("LOCK TABLE t12_drill.social_sources IN ACCESS SHARE MODE"))
    if not await session.scalar(text("""
        SELECT EXISTS (SELECT FROM pg_constraint
          WHERE conrelid = 't12_drill.social_sources'::regclass AND conname = 't101_no_owner'
            AND contype = 'c' AND convalidated AND pg_get_expr(conbin, conrelid) = '(owner_task_id IS NULL)')
    """)):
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
    if not await session.scalar(text("""
        SELECT EXISTS (SELECT FROM pg_constraint
          WHERE conrelid = 't101_hold.agent_task_sources'::regclass AND conname = 't101_no_links'
            AND contype = 'c' AND convalidated AND pg_get_expr(conbin, conrelid) = 'false')
    """)):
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
    schedule = await _source_schedule(session)
    if schedule is not None:
        links = _historical_source_links(schedule, tenant_id, list(source_ids))
        shared.update(await session.scalars(select(links.c.source_id)))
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


def schedule_link_table(schedule):
    """Use the same association table for projected reads and locked ORM operations."""
    from app.models.scheduling import schema

    if getattr(schedule, "__table__", schedule) is not schema.issued_schedules:
        raise SourceDeleteScopeError()
    return schema.agent_task_sources


async def current_source_reader_keys(session: AsyncSession, tenant_id: int, source_ids: list[int]):
    _require_reader_scope(tenant_id, source_ids)
    return _source_reader_keys(await _source_schedule(session), tenant_id, source_ids, for_usage=False)


def _historical_source_links(schedule, tenant_id: int, source_ids: list[int], *, for_usage=False):
    """Explicit links and lane ownership have different effects on a paused task."""
    from sqlalchemy import case, literal

    from app.models import SocialSource

    links = schedule_link_table(schedule).c
    # Keep the source as a dependency if its link has lost custody. Only
    # aggregate usage needs the original identity to avoid double counting.
    reader = links.agent_task_id
    if not for_usage:
        reader = case((schedule_source_scope(tenant_id, reader), reader)).label("agent_task_id")
    explicit = (
        select(links.source_id, reader, literal(False).label("owned"))
        .join(SocialSource, SocialSource.id == links.source_id)
        .where(SocialSource.tenant_id == tenant_id, links.source_id.in_(source_ids))
    )
    owners = select(SocialSource.id, SocialSource.owner_task_id, literal(True)).where(
        SocialSource.tenant_id == tenant_id, SocialSource.id.in_(source_ids), SocialSource.owner_task_id.is_not(None)
    )
    return explicit.union_all(owners).subquery()


def _other_local_sources(links, tenant_id, source_id):
    """A detached private link cannot stand in for the last usable source."""
    from app.models import SocialSource

    return (
        select(links.agent_task_id)
        .join(SocialSource, SocialSource.id == links.source_id)
        .where(links.source_id != source_id, schedule_source_scope(tenant_id, links.agent_task_id))
    )


async def source_delete_readers(session: AsyncSession, tenant_id: int, source_ids: list[int], *, count_usage=False):
    """Read blockers, plan counts and optional usage under the same storage check."""
    from sqlalchemy import and_

    _require_reader_scope(tenant_id, source_ids)
    schedule = await _source_schedule(session)
    in_plan = await plan_source_counts(session, tenant_id, source_ids)
    if schedule is None:
        return None, in_plan, in_plan if count_usage else {}

    refs = _historical_source_links(schedule, tenant_id, source_ids)
    links = schedule_link_table(schedule).c
    sibling = (
        _other_local_sources(links, tenant_id, refs.c.source_id)
        .where(links.agent_task_id == refs.c.agent_task_id)
        .exists()
    )
    # Unresolved or malformed readers remain anonymous holds.
    rows = (
        await session.execute(
            select(refs.c.source_id, refs.c.owned, schedule.id, schedule.name, schedule.is_active)
            .select_from(refs)
            .outerjoin(
                schedule, and_(schedule.id == refs.c.agent_task_id, schedule.id > 0, schedule.tenant_id == tenant_id)
            )
            .where(or_(refs.c.owned, schedule.id.is_(None), schedule.is_active, ~sibling))
            .order_by(refs.c.source_id, schedule.id)
        )
    ).all()

    usage = {}
    if count_usage:
        counts = _reader_counts(_source_reader_keys(schedule, tenant_id, source_ids, for_usage=True))
        usage = dict((await session.execute(counts)).all())
    return rows, in_plan, usage


def schedule_source_scope(tenant_id: int, task_id: int, *, source=None):
    """Keep inactive shared history. A private lane needs its exact schedule owner."""
    if source is None:
        from app.models import SocialSource

        source = SocialSource
    return (source.tenant_id == tenant_id) & or_(
        source.lane_private.is_(False) & source.owner_task_id.is_(None), source.owner_task_id == task_id
    )


async def schedule_source_evidence(
    session: AsyncSession, schedule, tenant_id: int, task_id: int, *, locked_row=None
) -> list[int] | None:
    """Scope ordinary reads by join. A writer supplies its freshly locked row."""
    from sqlalchemy import inspect

    from app.models import SocialSource

    table = schedule_link_table(schedule)
    links = table.c
    issued = select(links.source_id).where(links.agent_task_id == task_id).order_by(links.source_id)
    if locked_row is None:
        issued = issued.join(schedule, schedule.id == links.agent_task_id).where(schedule.tenant_id == tenant_id)
    else:
        if (
            type(locked_row) is not schedule
            or locked_row not in session
            or not inspect(locked_row).persistent
            or inspect(locked_row).identity != (task_id,)
            or inspect(locked_row).attrs.tenant_id.history.has_changes()
            or locked_row.tenant_id != tenant_id
            or locked_row.id != task_id
        ):
            raise SourceDeleteScopeError()
        issued = issued.with_for_update(read=True, of=table)
    selected = issued.cte("selected_sources")
    # Lock the eligible rows before the outer join. PostgreSQL cannot lock its nullable side.
    eligible = (
        select(SocialSource.id)
        .join(selected, selected.c.source_id == SocialSource.id)
        .where(schedule_source_scope(tenant_id, task_id))
        .order_by(SocialSource.id)
    )
    if locked_row is not None:
        eligible = eligible.with_for_update(read=True, of=SocialSource)
    available = eligible.cte("available_sources")
    query = (
        select(selected.c.source_id, available.c.id)
        .outerjoin(available, available.c.id == selected.c.source_id)
        .order_by(selected.c.source_id)
    )
    ids = []
    for source_id, available_id in await session.execute(query):
        if available_id is None or not valid_source_row_id(source_id):
            return None
        ids.append(source_id)
    return ids


def schedule_source_dependency(schedule, task_id):
    """Anonymous refusal only. Private ownership can predate the first explicit link."""
    from app.models import SocialSource

    links = schedule_link_table(schedule).c
    return (
        select(links.source_id).where(links.agent_task_id == task_id).exists()
        | select(SocialSource.id).where(SocialSource.owner_task_id == task_id).exists()
    )


async def schedule_has_sources(session: AsyncSession, schedule) -> bool:
    """Check both relationships after locking the exact schedule, including inactive sources."""
    from app.core.tenant_context import current_tenant_id, is_bypass

    tenant = current_tenant_id()
    if (
        is_bypass()
        or not valid_source_row_id(tenant)
        or tenant != schedule.tenant_id
        or not valid_source_row_id(schedule.id)
    ):
        raise SourceDeleteScopeError()
    model = await JobManager._schedule_model(session)
    return await session.scalar(select(schedule_source_dependency(model, schedule.id)))


async def schedule_selection_status(session: AsyncSession, task_id: int, expected: tuple[int, ...]) -> str:
    """Check a live selection and all its readable endpoints in the same statement."""
    from app.core.tenant_context import current_tenant_id, is_bypass
    from app.models import SocialSource

    tenant = current_tenant_id()
    if is_bypass() or not valid_source_row_id(tenant) or not valid_source_row_id(task_id):
        raise SourceDeleteScopeError()

    schedule = await JobManager._schedule_model(session)
    table = schedule_link_table(schedule)
    links = table.c
    # A missing, inactive or foreign source must not disappear from the comparison.
    rows = (
        await session.execute(
            select(links.source_id, SocialSource.id.label("available_id"))
            .select_from(schedule)
            .join(table, schedule.id == links.agent_task_id)
            .outerjoin(
                SocialSource,
                (SocialSource.id == links.source_id)
                & SocialSource.is_active.is_(True)
                & schedule_source_scope(tenant, task_id),
            )
            .where(schedule.tenant_id == tenant, schedule.id == task_id)
            .order_by(links.source_id)
            .limit(len(expected) + 1)
        )
    ).all()
    if [row.source_id for row in rows] != sorted(expected):
        return "scope_changed"
    if any(row.available_id is None for row in rows):
        return "source_unavailable"
    return "available"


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
    """Resolve the workspace first, then project only inputs for the selected preview."""
    from app.core.database import new_session
    from app.core.permissions import require_operator_scope
    from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope

    require_operator_scope()
    if not is_bypass() or current_tenant_id() is not None:
        raise PermissionError("Platform scope required")
    missing = ValueError(f"Task {task_id} not found")
    if not valid_source_row_id(task_id):
        raise missing
    async with new_session() as db:
        from app.models import Platform, SocialSource

        schedule = await JobManager._schedule_model(db)
        workspace = await db.scalar(select(schedule.tenant_id).where(schedule.id == task_id))
        if not valid_source_row_id(workspace):
            raise missing
        if tenant_id is not None and (not valid_source_row_id(tenant_id) or tenant_id != workspace):
            raise ValueError(f"Task {task_id} lives in another workspace")

        with tenant_scope(workspace):
            query = select(schedule.name, schedule.job_type).where(
                schedule.id == task_id, schedule.tenant_id == workspace
            )
            if import_platform is None:
                query = query.add_columns(schedule.payload["collection"].label("collection"))
            row = (await db.execute(query)).one_or_none()
            if row is None:
                raise missing
            fields = (
                SocialSource.id,
                SocialSource.external_id,
                SocialSource.source_type,
                SocialSource.owner_task_id,
                SocialSource.owner_card_id,
                SocialSource.lane_private,
                Platform.platform_type.label("platform"),
            )
            table = schedule_link_table(schedule)
            links = table.c
            # Keep broken links in the result so a bad sibling cannot turn into an empty selection.
            linked = await db.execute(
                select(*fields, SocialSource.name)
                .select_from(schedule)
                .join(table, schedule.id == links.agent_task_id)
                .outerjoin(
                    SocialSource, (SocialSource.id == links.source_id) & schedule_source_scope(workspace, task_id)
                )
                .outerjoin(Platform, Platform.id == SocialSource.platform_id)
                .where(schedule.id == task_id, schedule.tenant_id == workspace)
                .order_by(links.source_id)
            )
            sources = tuple(linked)
            if any(source.id is None or source.platform is None for source in sources):
                raise missing

            # A held or foreign-owned identity must still block a duplicate import.
            candidates = ()
            if import_platform is not None:
                candidates = tuple(
                    await db.execute(
                        select(*fields)
                        .select_from(SocialSource)
                        .join(Platform, SocialSource.platform_id == Platform.id)
                        .where(SocialSource.tenant_id == workspace, Platform.platform_type == import_platform)
                    )
                )
            return ScheduleLanePreview(
                id=task_id,
                tenant_id=workspace,
                name=row.name,
                job_type=row.job_type,
                payload={"collection": row.collection} if import_platform is None else {},
                sources=sources,
                workspace_sources=candidates,
            )


@dataclass(frozen=True)
class SourceSchedule:
    """The detail card and readiness check need no historical ORM relationships."""

    id: int
    name: str
    linked: bool
    is_active: bool
    cron_expr: str
    next_run_at: datetime | None
    effective_active: bool


async def source_schedule_readers(
    session: AsyncSession, tenant_id: int, source_id: int, *, source_is_active: bool, with_readiness: bool = False
):
    """Read historical labels for analytics, or schedules for detail, within the caller's transaction."""
    _require_reader_scope(tenant_id, [source_id])
    schedule = await _source_schedule(session)
    if schedule is None:
        return []

    from sqlalchemy import case
    from sqlalchemy.orm import aliased

    from app.jobs.source_activity import SOURCE_JOB_TYPES, has_discovery_inputs
    from app.models import AgentScenario, SocialSource

    links = schedule_link_table(schedule).c
    selection = select(links.source_id).where(links.agent_task_id == schedule.id)
    linked = selection.where(links.source_id == source_id).exists()
    applies = linked
    if source_is_active:
        # Any explicit link, even one whose target is no longer visible, rules out the default.
        applies = or_(linked, SocialSource.available_for_task_binding(tenant_id) & ~selection.exists())
    query = (
        select(schedule.id, schedule.name, linked.label("linked"))
        .select_from(schedule)
        .join(SocialSource, SocialSource.id == source_id)
        .where(
            schedule_source_scope(tenant_id, schedule.id),
            schedule.tenant_id == tenant_id,
            schedule.id > 0,
            schedule.job_type.in_(SOURCE_JOB_TYPES),
            applies,
        )
        .order_by(schedule.created_at.desc(), schedule.id.desc())
    )
    if not with_readiness:
        return (await session.execute(query)).all()

    scenario_active = (
        select(AgentScenario.id)
        .where(
            AgentScenario.id == schedule.agent_scenario_id,
            AgentScenario.tenant_id == tenant_id,
            AgentScenario.is_active.is_(True),
        )
        .exists()
    )
    sibling = aliased(SocialSource)
    active_selection = (
        selection.join(sibling, sibling.id == links.source_id)
        .where(schedule_source_scope(tenant_id, schedule.id, source=sibling), sibling.is_active.is_(True))
        .exists()
    )
    plan = schedule.payload["task_plan"]
    query = query.add_columns(
        schedule.is_active,
        schedule.cron_expr,
        schedule.next_run_at,
        or_(schedule.agent_scenario_id.is_(None), scenario_active).label("scenario_ready"),
        active_selection.label("active_selection"),
        case((plan["source_scope"].as_string() == "discovery", plan["collection"])).label("discovery"),
    )
    # An unlinked result already matched this active shared source above.
    return [
        SourceSchedule(
            row.id,
            row.name,
            row.linked,
            row.is_active,
            row.cron_expr,
            row.next_run_at,
            row.is_active
            and row.scenario_ready
            and (not row.linked or row.active_selection or has_discovery_inputs(row.discovery)),
        )
        for row in await session.execute(query)
    ]


def _source_reader_keys(schedule, tenant_id: int, source_ids: list[int], *, for_usage: bool):
    """Internal reader keys, before task visibility checks. Deduplicate across plans, legacy task aliases and owned lanes."""
    from sqlalchemy import and_, union

    plans = plan_source_readers(tenant_id, source_ids).subquery()
    canonical = select(plans.c.source_id, plans.c.task_id.label("reader_id"))
    if schedule is None:
        return canonical.subquery()

    from app.models.planner.legacy import AGENT_NAMESPACE, LegacyTaskId

    legacy = _historical_source_links(schedule, tenant_id, source_ids, for_usage=for_usage)
    # Unmapped positive legacy IDs live in a separate (negative) key space.
    readers = (
        select(legacy.c.source_id, func.coalesce(LegacyTaskId.task_id, -legacy.c.agent_task_id).label("reader_id"))
        .join(schedule, schedule.id == legacy.c.agent_task_id)
        .outerjoin(
            LegacyTaskId,
            and_(
                LegacyTaskId.tenant_id == tenant_id,
                LegacyTaskId.legacy_namespace == AGENT_NAMESPACE,
                LegacyTaskId.legacy_id == schedule.id,
                LegacyTaskId.resolution == "mapped",
            ),
        )
        .where(schedule.tenant_id == tenant_id, schedule.id > 0)
    )
    if not for_usage:
        # An unreadable mirror must never create a link to a card. The
        # independent plan or owner branch can still prove a current reader.
        readers = readers.where(or_(LegacyTaskId.legacy_id.is_(None), LegacyTaskId.readable_mapping()))
    return union(readers, canonical).subquery()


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
    schedule = await _source_schedule(session)
    if schedule is None:
        if source.owner_task_id is not None:
            raise SourceDeleteScopeError()
        return ()

    links = schedule_link_table(schedule).c
    linked_ids = set(await session.scalars(select(links.agent_task_id).where(links.source_id == source.id)))
    if source.lane_private and any(reader != source.owner_task_id for reader in linked_ids):
        raise SourceDeleteScopeError()
    # An owner may already read a private lane before its first explicit link.
    task_ids = linked_ids.copy()
    if source.owner_task_id is not None:
        task_ids.add(source.owner_task_id)
    if not task_ids:
        return ()
    if not all(map(valid_source_row_id, task_ids)):
        raise SourceDeleteScopeError()

    readers = (
        await session.execute(
            select(schedule.id, schedule.name, schedule.is_active)
            .where(schedule.tenant_id == source.tenant_id, schedule.id.in_(task_ids))
            .order_by(schedule.id)
            .with_for_update()
        )
    ).all()
    if {row.id for row in readers} != task_ids:
        # A missing or foreign dependency cannot authorize deletion.
        raise SourceDeleteScopeError()

    # Only a surviving link in this workspace can preserve explicit scope.
    # Check for siblings without loading all their IDs on a refusal.
    has_other = set()
    if linked_ids:
        has_other = set(
            await session.scalars(
                _other_local_sources(links, source.tenant_id, source.id)
                .where(links.agent_task_id.in_(linked_ids))
                .distinct()
            )
        )
    active = tuple(TaskRef(row.id, row.name) for row in readers if row.is_active)
    last = tuple(
        TaskRef(row.id, row.name)
        for row in readers
        if not row.is_active and row.id in linked_ids and row.id not in has_other
    )
    if active or last:
        return SourceDeleteBlocked(source.id, source.name, active_tasks=active, last_source_tasks=last)

    # Confirmation binds the identity of each link, including surviving siblings.
    affected = []
    if linked_ids:
        affected = [
            tuple(row)
            for row in await session.execute(
                select(links.agent_task_id, links.source_id)
                .where(links.agent_task_id.in_(linked_ids))
                .order_by(links.agent_task_id, links.source_id)
                .with_for_update()
            )
        ]
    if source.owner_task_id is not None and source.owner_task_id not in linked_ids:
        affected.append((source.owner_task_id, None))
    return tuple(affected)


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
