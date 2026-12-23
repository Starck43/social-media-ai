from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional, Sequence

from app.core.database import with_db_session
from app.core.permissions import require_permission
from app.tasks.schedule_storage import (
    ScheduleRetired,
    delivery_paused,
    legacy_schedules_available,
    require_schedule_storage,
)
from app.types import ActionType

from .base_manager import BaseManager
from .task_inputs import SOURCE_BASED_JOB_TYPES, TaskInputsMixin

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ..scheduling.agent_task import AgentTask


class AgentTaskManager(TaskInputsMixin, BaseManager):
    """Manager for AgentTask model: cron validation and next-run computation."""

    def __init__(self):
        from ..scheduling.agent_task import AgentTask

        super().__init__(AgentTask)

    @staticmethod
    def _require_job_retention_permission(job_type: str | None) -> None:
        if job_type != "prune":
            return
        from app.core.permissions import PermissionDeniedError, get_current_user, has_permission

        user = get_current_user()
        if not has_permission(user, "job", ActionType.UPDATE):
            raise PermissionDeniedError("Missing permission: job.update")

    @staticmethod
    def _validate_write_fields(kwargs: dict[str, Any]) -> None:
        """Keep ORM assignment out of scoped ID validation and source link changes."""
        reserved = {"launch_key", "launch_fingerprint", "launch_job_id"}.intersection(kwargs)
        if reserved:
            raise ValueError(f"Task launch identity fields are server-managed: {', '.join(sorted(reserved))}")
        if {"tenant", "agent_scenario", "sources"}.intersection(kwargs):
            raise ValueError("AgentTask relationships cannot be assigned directly")

    @require_permission("agenttask", ActionType.CREATE)
    @with_db_session
    async def create(self, session: "AsyncSession", **kwargs: Any) -> "AgentTask":
        self._validate_write_fields(kwargs)
        if delivery_paused(kwargs.get("job_type")):
            raise ScheduleRetired("scheduled_delivery_paused")
        if kwargs.get("job_type") == "social.brief":
            raise ValueError("Use the signed morning brief schedule service")
        self._require_job_retention_permission(kwargs.get("job_type"))
        self._validate_job_retention_schedule(kwargs.get("job_type"), kwargs.get("payload"), kwargs.get("cron_expr"))
        self._validate_task_plan_binding(
            kwargs.get("job_type"), kwargs.get("payload"), kwargs.get("cron_expr"), kwargs.get("agent_scenario_id")
        )
        await require_schedule_storage(session)
        # Resolve the tenant through BaseManager's normal context/bootstrap path
        # before validating the scenario, so the FK failure is a domain error.
        stamped = await self._apply_tenant(session, dict(kwargs))
        await self._validate_scenario_binding(session, stamped["tenant_id"], stamped.get("agent_scenario_id"))
        return await super()._create_row(session=session, **stamped)

    # Fields that define what the next occurrence will do. A change to any of
    # them makes an already queued occurrence a stale plan: it carries the
    # payload/schedule snapshot taken at admission time.
    PENDING_OCCURRENCE_FIELDS = (
        "job_type",
        "cron_expr",
        "payload",
        "agent_scenario_id",
        "next_run_at",
        "trigger_type",
        "trigger_config",
        "action_type",
        "rate_limit_per_hour",
        "cooldown_seconds",
        "dry_run",
    )

    @classmethod
    def _replaces_pending_occurrence(cls, current: "AgentTask", values: dict[str, Any]) -> bool:
        """Whether this update invalidates the task's queued occurrence."""
        if values.get("is_active") is False and current.is_active is not False:
            return True
        return any(
            field in values and values[field] != getattr(current, field, None)
            for field in cls.PENDING_OCCURRENCE_FIELDS
        )

    async def _lock_task_for_mutation(self, session: "AsyncSession", task_id: int):
        """Take the admission gate before a task row lock and refresh identity state."""
        from sqlalchemy import select

        from ..scheduling.agent_task import AgentTask
        from .job_manager import JobManager

        current = await self.for_execution(task_id, session=session)
        if current is None:
            return None
        tenant_id = current.tenant_id
        await JobManager.lock_source_admission(session, tenant_id)
        row = (
            await session.execute(
                select(AgentTask)
                .where(AgentTask.id == task_id, AgentTask.tenant_id == tenant_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if row is not None:
            from app.services.planner.legacy_migration import compatibility_writer

            await compatibility_writer.require_agent_writer(session, row)
        return row

    @require_permission("agenttask", ActionType.UPDATE)
    @with_db_session
    async def update_by_id(self, instance_id: int, session: "AsyncSession", **kwargs: Any) -> Optional["AgentTask"]:
        if {"id", "tenant_id"}.intersection(kwargs):
            raise ValueError("AgentTask identity fields cannot be updated")
        self._validate_write_fields(kwargs)
        current = await self._lock_task_for_mutation(session, instance_id)
        if current is None:
            return None
        if kwargs.get("job_type") == "social.brief":
            raise ValueError("Use the signed morning brief schedule service")
        if delivery_paused(kwargs.get("job_type")) or (
            delivery_paused(current.job_type) and kwargs != {"is_active": False}
        ):
            raise ScheduleRetired("scheduled_delivery_paused")
        if current.job_type == "social.brief" and set(kwargs) - {"is_active"}:
            raise ValueError("Morning brief tasks are managed by their schedule form")
        self._require_job_retention_permission(getattr(current, "job_type", None))
        self._require_job_retention_permission(kwargs.get("job_type"))
        self._validate_job_retention_schedule(
            kwargs.get("job_type", current.job_type),
            kwargs.get("payload", current.payload),
            kwargs.get("cron_expr", current.cron_expr),
        )
        from app.services.task_plans import validate_vk_access_retained

        validate_vk_access_retained(
            current.payload, kwargs.get("payload", current.payload), job_type=kwargs.get("job_type", current.job_type)
        )
        self._validate_task_plan_binding(
            kwargs.get("job_type", current.job_type),
            kwargs.get("payload", current.payload),
            kwargs.get("cron_expr", current.cron_expr),
            kwargs.get("agent_scenario_id", current.agent_scenario_id),
        )
        await self._validate_scenario_binding(
            session,
            current.tenant_id,
            kwargs.get("agent_scenario_id", current.agent_scenario_id),
        )
        replaces_pending = self._replaces_pending_occurrence(current, kwargs)
        updated = await super()._update_row(instance_id, session=session, **kwargs)
        if replaces_pending and updated is not None:
            from .job_manager import JobManager

            await JobManager().delete_pending_for_task(session, tenant_id=updated.tenant_id, task_id=updated.id)
        if updated is not None:
            from app.services.planner.legacy_migration import compatibility_writer

            await compatibility_writer.refresh_agent(session, updated)
        return updated

    @require_permission("agenttask", ActionType.UPDATE)
    async def update(self, **values: Any) -> int:
        """An old batch edit must never rearm aliases or invalidate queued jobs."""
        raise ScheduleRetired("retired_schedule_bulk_update")

    @staticmethod
    async def _release_sources(session: "AsyncSession", task: "AgentTask") -> None:
        """Keep owned lanes out of the all-active fallback after removing their owner."""
        from sqlalchemy import update

        from app.models import Source

        await session.execute(
            update(Source)
            .where(Source.tenant_id == task.tenant_id, Source.owner_task_id == task.id)
            .values(owner_task_id=None, is_active=False)
        )

    @require_permission("agenttask", ActionType.DELETE)
    @with_db_session
    async def delete_by_id(self, instance_id: int, session: "AsyncSession") -> bool:
        current = await self._lock_task_for_mutation(session, instance_id)
        if current is None:
            return False
        self._require_job_retention_permission(getattr(current, "job_type", None))
        from .job_manager import JobManager

        # A deleted task must not leave a queued run behind: the job FK is
        # SET NULL, so without this the occurrence would still execute with the
        # removed task's payload. Claimed rows keep their own recovery policy.
        await JobManager().delete_pending_for_task(session, tenant_id=current.tenant_id, task_id=current.id)
        from app.services.planner.legacy_migration import compatibility_writer

        await compatibility_writer.delete_agent(session, current)
        await self._release_sources(session, current)
        return await super()._delete_row(instance_id, session=session)

    @require_permission("agenttask", ActionType.DELETE)
    async def delete(self, session: AsyncSession | None = None, **filters: Any) -> int:
        """Gate filtered deletion just like delete_by_id; preserve base semantics."""
        from app.core.database import async_session_maker

        if session is not None:
            return await self._delete_with_queued_cleanup(session, filters)
        async with async_session_maker() as owned:
            try:
                count = await self._delete_with_queued_cleanup(owned, filters)
                await owned.commit()
            except Exception:
                await owned.rollback()
                raise
        return count

    async def _delete_with_queued_cleanup(self, session: "AsyncSession", filters: dict[str, Any]) -> int:
        from ..scheduling.agent_task import AgentTask
        from .job_manager import JobManager

        await require_schedule_storage(session)
        matching = list(await self.get_queryset(session).filter(**filters).all())
        tenant_ids = sorted({task.tenant_id for task in matching})
        for tenant_id in tenant_ids:
            await JobManager.lock_source_admission(session, tenant_id)
        if matching:
            matching = list(
                (
                    await session.execute(
                        self.get_queryset(session)
                        .filter(**filters)
                        .filter(AgentTask.id.in_([task.id for task in matching]))
                        .to_select()
                        .order_by(AgentTask.tenant_id, AgentTask.id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                )
                .scalars()
                .all()
            )
        from app.services.planner.legacy_migration import compatibility_writer

        for task in matching:
            self._require_job_retention_permission(task.job_type)
            await compatibility_writer.require_agent_writer(session, task)
        job_manager = JobManager()

        for task in matching:
            await job_manager.delete_pending_for_task(session, tenant_id=task.tenant_id, task_id=task.id)
            await compatibility_writer.delete_agent(session, task)
            await self._release_sources(session, task)
            await session.delete(task)
        await session.flush()
        return len(matching)

    @require_permission("agenttask", ActionType.UPDATE)
    async def set_sources(self, task_id: int, source_ids: list[int], session: "AsyncSession | None" = None) -> int:
        """Replace the task's source links with exactly `source_ids`.

        Historical callers can pass their session to keep link changes,
        queued-job cleanup and the schedule edit in one transaction.
        """
        return await self._mutate_task_sources(task_id, source_ids, replace=True, session=session)

    @require_permission("agenttask", ActionType.UPDATE)
    async def add_sources(self, task_id: int, source_ids: list[int], session: "AsyncSession | None" = None) -> int:
        """Link sources to the task, keeping the links that already exist."""
        return await self._mutate_task_sources(task_id, source_ids, replace=False, session=session)

    @staticmethod
    async def _validate_scenario_binding(session, tenant_id: int, scenario_id: int | None) -> None:
        if scenario_id is None:
            return
        if type(scenario_id) is not int or not 0 < scenario_id <= 2_147_483_647:
            raise ValueError("Invalid scenario ID")
        from sqlalchemy import select

        from ..analysis.agent_scenario import AgentScenario

        identity = (
            await session.execute(
                select(AgentScenario.id)
                .where(AgentScenario.id == scenario_id, AgentScenario.tenant_id == tenant_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if identity is None:
            raise ValueError("Scenario is unavailable in this workspace")

    async def lock_source_target(self, session: "AsyncSession", task_id: int):
        """Keep both kinds of source relation out of transferred identity aliases."""
        from sqlalchemy import select

        from app.tasks.maintenance import has_maintenance_schedules

        from ..scheduling.maintenance import MaintenanceSchedule

        if type(task_id) is not int or task_id <= 0:
            raise ValueError("Invalid task ID")
        task = await self._lock_task_for_mutation(session, task_id)
        if task is not None and await has_maintenance_schedules(session):
            if await session.scalar(
                select(MaintenanceSchedule.legacy_id).where(
                    MaintenanceSchedule.tenant_id == task.tenant_id, MaintenanceSchedule.legacy_id == task_id
                )
            ):
                raise ValueError("A maintenance schedule cannot own or link sources")
        return task

    async def _mutate_task_sources(
        self,
        task_id: int,
        source_ids: list[int],
        *,
        replace: bool,
        session: "AsyncSession | None" = None,
    ) -> int:
        """Change source links under the same gate and task lock as admission."""
        from sqlalchemy import delete as sa_delete
        from sqlalchemy import select
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        from ..collection.source import Source
        from ..scheduling.agent_task import agent_task_sources
        from .job_manager import JobManager

        if type(task_id) is not int or task_id <= 0:
            raise ValueError("Invalid task ID")
        if any(type(value) is not int or value <= 0 for value in source_ids):
            raise ValueError("Invalid source IDs")
        values = sorted(set(source_ids))
        if not replace and not values:
            return 0
        async with self._get_owned_session(session) as db:
            task = await self.lock_source_target(db, task_id)
            if task is None:
                return 0
            sources = (
                (
                    await db.execute(
                        select(Source)
                        .where(Source.tenant_id == task.tenant_id, Source.id.in_(values))
                        .order_by(Source.id)
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
                if values
                else []
            )
            if {source.id for source in sources} != set(values):
                raise ValueError("Task sources must belong to the same workspace")
            if any(
                (source.owner_task_id is not None or source.lane_private) and source.owner_task_id != task.id
                for source in sources
            ):
                raise ValueError("A task-owned source cannot be linked to another task")
            existing = set(
                (
                    await db.execute(
                        select(agent_task_sources.c.source_id).where(agent_task_sources.c.agent_task_id == task_id)
                    )
                )
                .scalars()
                .all()
            )
            added = set(values) - existing
            changed = existing != set(values) if replace else bool(added)
            if changed:
                await JobManager().delete_pending_for_task(db, tenant_id=task.tenant_id, task_id=task_id)
                if replace:
                    await db.execute(sa_delete(agent_task_sources).where(agent_task_sources.c.agent_task_id == task_id))
                    if values:
                        await db.execute(
                            pg_insert(agent_task_sources).values(
                                [{"agent_task_id": task_id, "source_id": source_id} for source_id in values]
                            )
                        )
                else:
                    await db.execute(
                        pg_insert(agent_task_sources)
                        .values([{"agent_task_id": task_id, "source_id": source_id} for source_id in sorted(added)])
                        .on_conflict_do_nothing()
                    )
                from app.services.planner.legacy_migration import compatibility_writer

                await compatibility_writer.refresh_agent(db, task)
            return len(values)

    @with_db_session
    async def for_execution(
        self,
        task_id: int,
        *,
        session: "AsyncSession",
        tenant_id: int | None = None,
        include_inputs: bool = False,
    ) -> "AgentTask | None":
        """Distinguish a missing live row from a retired reference before any fallback."""

        await require_schedule_storage(session)
        query = self.filter(session=session, id=task_id)
        if tenant_id is not None:
            query = query.filter(tenant_id=tenant_id)
        if include_inputs:
            query = query.prefetch_related("sources", "sources.platform", "agent_scenario")
        return await query.first()

    @with_db_session
    async def get_sources(self, task_id: int, *, session: "AsyncSession") -> list[int]:
        """Project sorted links in the same scoped query that checks task visibility."""

        from ..scheduling.agent_task import AgentTask, agent_task_sources

        await require_schedule_storage(session)
        links = agent_task_sources.c
        rows = await (
            self.filter(session=session, id=task_id)
            .join(agent_task_sources, AgentTask.id == links.agent_task_id)
            .values(AgentTask.id, links.source_id)
            .order_by(links.source_id)
            .rows()
        )
        return [source_id for _, source_id in rows]

    async def for_source(
        self,
        source_id: int,
        tenant_id: int,
        *,
        source_is_active: bool = True,
        include_all_active: bool = True,
    ) -> list["AgentTask"]:
        """Tasks that schedule analysis for one source in an explicit tenant.

        Explicitly linked tasks are included even when paused. Tasks with no
        source links act on all active sources, so they apply only while this
        source is active. Callers may disable that fallback when resolving the
        historic explicit-link-first source window.
        """
        from sqlalchemy import exists, literal, not_, or_, select

        from ..scheduling.agent_task import AgentTask, agent_task_sources

        linked = exists(
            select(literal(1)).where(
                agent_task_sources.c.agent_task_id == AgentTask.id,
                agent_task_sources.c.source_id == source_id,
            )
        )
        criteria = [
            AgentTask.tenant_id == tenant_id,
            AgentTask.job_type.in_(tuple(SOURCE_BASED_JOB_TYPES)),
        ]
        if include_all_active and source_is_active:
            any_link = exists(select(literal(1)).where(agent_task_sources.c.agent_task_id == AgentTask.id))
            criteria.append(or_(linked, not_(any_link)))
        else:
            criteria.append(linked)
        return await (
            self.filter(*criteria)
            .prefetch_related("agent_scenario", "sources")
            .order_by(AgentTask.created_at.desc(), AgentTask.id.desc())
        )

    async def delete_blockers_for_sources(
        self, source_ids: Sequence[int], tenant_id: int
    ) -> dict[int, list["AgentTask"]]:
        """Return active readers and paused last-link tasks in one scoped query.

        The source list asks whether each row may be deleted. Active tasks
        block while they explicitly read it; a paused task blocks only when
        this is its sole explicit source, since an empty link set means all
        active sources when the task resumes.
        """
        from sqlalchemy import func, or_, select

        from ..scheduling.agent_task import AgentTask, agent_task_sources

        ids = sorted({int(sid) for sid in source_ids if sid is not None})
        if not ids:
            return {}
        tenant_criteria = [*self._tenant_criterion(), AgentTask.tenant_id == tenant_id]
        link_counts = (
            select(
                agent_task_sources.c.agent_task_id,
                func.count().label("link_count"),
            )
            .select_from(AgentTask)
            .join(agent_task_sources, agent_task_sources.c.agent_task_id == AgentTask.id)
            .where(*tenant_criteria)
            .group_by(agent_task_sources.c.agent_task_id)
            .subquery("task_source_link_counts")
        )
        query = self.get_queryset()
        stmt = (
            select(
                agent_task_sources.c.source_id,
                AgentTask.id,
                AgentTask.name,
                AgentTask.is_active,
            )
            .select_from(AgentTask)
            .join(agent_task_sources, agent_task_sources.c.agent_task_id == AgentTask.id)
            .join(link_counts, link_counts.c.agent_task_id == AgentTask.id)
            .where(
                *tenant_criteria,
                agent_task_sources.c.source_id.in_(ids),
                or_(AgentTask.is_active.is_(True), link_counts.c.link_count == 1),
            )
        )
        async with query._get_session() as session:
            rows = (await session.execute(stmt)).all()
        linked: dict[int, list[AgentTask]] = {}
        for source_id, task_id, name, is_active in rows:
            linked.setdefault(int(source_id), []).append(
                AgentTask(id=int(task_id), name=str(name), is_active=bool(is_active))
            )
        return linked

    @staticmethod
    def _task_effectively_active(task, workspace_active_source_ids) -> bool:
        """Whether a task is effectively active — i.e. should be scheduled/shown as active.

        A task is effectively active only when all of:
          - its own `is_active` flag is set;
          - its scenario (if one is chosen) is active — a deactivated scenario
            suspends every task bound to it;
          - if its job type operates on sources (collect/analyze) it has at
            least one active source: an explicit linked source that is active,
            or (with no linked sources, which works over "all active sources")
            any active source in the workspace. Workspace/memory-level types
            (digest/prune/learn/reflect) never need a source.

        `workspace_active_source_ids` is the set of active source ids in the task's
        workspace, used only for the "no linked sources" case.
        """
        if not getattr(task, "is_active", False):
            return False
        scenario = getattr(task, "agent_scenario", None)
        if scenario is not None and not scenario.is_active:
            return False
        if not AgentTaskManager.requires_sources(getattr(task, "job_type", "") or ""):
            return True
        payload = getattr(task, "payload", None)
        plan = payload.get("task_plan") if isinstance(payload, dict) else None
        source_scope = plan.get("source_scope") if isinstance(plan, dict) else None
        if source_scope == "discovery":
            collection = plan.get("collection")
            discovery = collection.get("discovery") if isinstance(collection, dict) else None
            if (
                isinstance(discovery, dict)
                and discovery.get("queries")
                and (discovery.get("communities") or discovery.get("people"))
            ) or (isinstance(collection, dict) and collection.get("queries")):
                return True
        linked = task.sources or []
        if linked:
            # Explicit links: active iff at least one is active — no fallback.
            return any(getattr(s, "is_active", True) for s in linked)
        # No linked sources -> operates over "all active sources".
        return bool(workspace_active_source_ids)

    async def get_workspace_active_source_ids(self) -> set[int]:
        """Active non-lane source ids in the current (tenant-scoped) workspace.

        A task-scoped query lane (`owner_task_id` set) is owned by the task that
        created it. It never counts as a generic source: the "no linked sources
        means all active" fallback must not let one task collect through
        another task's search lane.
        """
        from app.core.tenant_context import current_tenant_id

        from ..collection.source import Source

        rows = (
            await Source.objects.filter(Source.available_for_task_binding(current_tenant_id())).values(Source.id).rows()
        )
        return {r.id for r in rows}

    async def effective_active_map(
        self, tasks: list["AgentTask"], workspace_active_source_ids: Optional[set[int]] = None
    ) -> dict[int, bool]:
        """`{task_id: is_effectively_active}` for a batch of tasks.

        A task bound to a deactivated scenario, or a source-based task (collect/
        analyze) with no active source to operate on, is not effectively active,
        regardless of its `is_active` flag. Pass `workspace_active_source_ids` to
        avoid a second query when the caller already holds the workspace's active
        source ids.
        """
        active = (
            workspace_active_source_ids
            if workspace_active_source_ids is not None
            else await self.get_workspace_active_source_ids()
        )
        return {t.id: self._task_effectively_active(t, active) for t in tasks}

    @with_db_session
    async def record_result(
        self, task_id: int, status: str, error: Optional[str] = None, *, session: "AsyncSession"
    ) -> None:
        """Project a worker outcome onto a retained schedule and its alias together."""
        from app.services.planner.legacy_migration import compatibility_writer

        await require_schedule_storage(session)
        row = await super()._update_row(
            task_id, session=session, last_run_at=datetime.now(timezone.utc), last_status=status, last_error=error
        )
        if row is not None:
            await compatibility_writer.refresh_agent(session, row)
