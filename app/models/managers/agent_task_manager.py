from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from app.core.database import with_db_session
from app.core.permissions import require_permission
from app.services.collection.source_deletion import schedule_source_scope, valid_source_row_id
from app.tasks.schedule_storage import (
    ScheduleRetired,
    delivery_paused,
    require_schedule_storage,
)
from app.types import ActionType

from .base_manager import BaseManager
from .task_inputs import TaskInputsMixin

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ..scheduling.agent_task import AgentTask


def _validate_task_id(task_id: int) -> None:
    if not valid_source_row_id(task_id):
        raise ValueError("Invalid task ID")


def recurring_user_schedule_count(tenant_id: int):
    """Build the intact-store count for the same statement snapshot as native slots."""
    from sqlalchemy import and_, func, or_, select
    from sqlalchemy.dialects.postgresql import JSONB

    from app.tasks.bootstrap import DEFAULT_TASKS, RETIRED_SOURCE_DEFAULTS

    from ..collection.source import Source
    from ..scheduling.agent_task import AgentTask, agent_task_sources

    # A user-provided name alone cannot exempt a custom schedule.
    default = or_(
        *(
            and_(
                AgentTask.name == name,
                AgentTask.job_type == job,
                AgentTask.cron_expr == cron,
                AgentTask.payload.cast(JSONB) == payload,
            )
            for name, (cron, job, payload) in (DEFAULT_TASKS | RETIRED_SOURCE_DEFAULTS).items()
        )
    )
    system = and_(
        default,
        AgentTask.agent_scenario_id.is_(None),
        AgentTask.trigger_type.is_(None),
        AgentTask.action_type.is_(None),
        AgentTask.launch_key.is_(None),
        AgentTask.launch_job_id.is_(None),
        AgentTask.launch_fingerprint.is_(None),
        AgentTask.cooldown_seconds.is_(None),
        AgentTask.rate_limit_per_hour.is_(None),
        or_(AgentTask.trigger_config.is_(None), AgentTask.trigger_config.cast(JSONB).in_([{}, JSONB.NULL])),
        ~select(agent_task_sources.c.source_id).where(agent_task_sources.c.agent_task_id == AgentTask.id).exists(),
        # A private lane can exist before the first explicit selection.
        ~select(Source.id).where(Source.owner_task_id == AgentTask.id).exists(),
        ~AgentTask.dry_run,
    )
    return (
        select(func.count(AgentTask.id))
        .where(AgentTask.tenant_id == tenant_id, AgentTask.is_active, AgentTask.cron_expr != "@once", ~system)
        .scalar_subquery()
    )


async def lock_source_owner(session: AsyncSession, task_id: int) -> AgentTask | None:
    """Resolve the registered schedule manager only inside a verified transaction."""
    from sqlalchemy import select

    from app.tasks.maintenance import has_maintenance_schedules

    _validate_task_id(task_id)
    await require_schedule_storage(session)
    from ..scheduling.agent_task import AgentTask
    from ..scheduling.maintenance import MaintenanceSchedule

    task = await AgentTask.objects._lock_current_task(session, task_id)
    if task is not None and await has_maintenance_schedules(session):
        if await session.scalar(
            select(MaintenanceSchedule.legacy_id).where(
                MaintenanceSchedule.tenant_id == task.tenant_id, MaintenanceSchedule.legacy_id == task_id
            )
        ):
            raise ValueError("A maintenance schedule cannot own or link sources")
    return task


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

    def _validate_create_fields(self, kwargs: dict[str, Any]) -> None:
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

    @require_permission("agenttask", ActionType.CREATE)
    @with_db_session
    async def create(self, session: "AsyncSession", **kwargs: Any) -> "AgentTask":
        """Reject stale creation even while the old storage remains available."""
        self._validate_create_fields(kwargs)
        await require_schedule_storage(session)
        raise ScheduleRetired("retired_schedule_create")

    async def _lock_task_for_mutation(self, session: "AsyncSession", task_id: int):
        """Take the admission gate before a task row lock and refresh identity state."""
        await require_schedule_storage(session)
        return await self._lock_current_task(session, task_id)

    async def _lock_current_task(self, session: AsyncSession, task_id: int):
        from sqlalchemy import select

        from .job_manager import JobManager

        tenant_id = await session.scalar(
            select(self.model.tenant_id).where(self.model.id == task_id, *self._tenant_criterion())
        )
        if tenant_id is None:
            return None
        await JobManager.lock_source_admission(session, tenant_id)
        row = (
            await session.execute(
                select(self.model)
                .where(self.model.id == task_id, self.model.tenant_id == tenant_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if row is not None:
            from app.services.planner.legacy_migration import compatibility_writer

            await compatibility_writer.require_agent_writer(session, row)
        return row

    async def _lock_and_validate_update(
        self, session: "AsyncSession", instance_id: int, kwargs: dict[str, Any]
    ) -> Optional["AgentTask"]:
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
        return current

    @staticmethod
    async def _refresh_after_update(session: "AsyncSession", updated: "AgentTask", *, replaces_pending: bool) -> None:
        if replaces_pending:
            from .job_manager import JobManager

            await JobManager().delete_pending_for_task(session, tenant_id=updated.tenant_id, task_id=updated.id)
        from app.services.planner.legacy_migration import compatibility_writer

        await compatibility_writer.refresh_agent(session, updated)

    @require_permission("agenttask", ActionType.UPDATE)
    @with_db_session
    async def update_by_id(self, instance_id: int, session: "AsyncSession", **kwargs: Any) -> Optional["AgentTask"]:
        """Allow a scoped stop, never a new plan, reactivation or worker outcome."""
        current = await self._lock_and_validate_update(session, instance_id, kwargs)
        if current is None:
            return None
        if len(kwargs) != 1 or kwargs.get("is_active") is not False:
            raise ScheduleRetired("retired_schedule_update")

        was_active = current.is_active
        current.is_active = False
        await session.flush()
        await session.refresh(current)
        await self._refresh_after_update(session, current, replaces_pending=was_active)
        return current

    @require_permission("agenttask", ActionType.UPDATE)
    async def update(self, **values: Any) -> int:
        """An old batch edit must never rearm aliases or invalidate queued jobs."""
        raise ScheduleRetired("retired_schedule_bulk_update")

    @require_permission("agenttask", ActionType.DELETE)
    @with_db_session
    async def delete_by_id(self, instance_id: int, session: "AsyncSession") -> bool:
        current = await self._lock_task_for_mutation(session, instance_id)
        if current is None:
            return False
        self._require_job_retention_permission(getattr(current, "job_type", None))
        raise ScheduleRetired("retired_schedule_delete")

    @require_permission("agenttask", ActionType.DELETE)
    async def delete(self, session: AsyncSession | None = None, **filters: Any) -> int:
        """Refuse stale bulk cleanup without selecting or locking the matching schedules."""
        async with self._get_owned_session(session) as db:
            await require_schedule_storage(db)
            raise ScheduleRetired("retired_schedule_delete")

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

    @staticmethod
    async def _lock_link_sources(db: "AsyncSession", task: "AgentTask", values: list[int]) -> None:
        """Validate the requested sources in ID order under the admission and task locks."""
        from sqlalchemy import select

        from ..collection.source import Source

        # Read the locked columns directly. A caller may have loaded the source before a custody change.
        sources = (
            await db.execute(
                select(Source.id, Source.owner_task_id, Source.lane_private)
                .where(Source.tenant_id == task.tenant_id, Source.id.in_(values))
                .order_by(Source.id)
                .with_for_update()
            )
        ).all()
        if {source.id for source in sources} != set(values):
            raise ValueError("Task sources must belong to the same workspace")
        if any(
            (source.owner_task_id is not None or source.lane_private) and source.owner_task_id != task.id
            for source in sources
        ):
            raise ValueError("A task-owned source cannot be linked to another task")

    @require_permission("agenttask", ActionType.UPDATE)
    async def add_sources(self, task_id: int, source_ids: list[int], session: "AsyncSession | None" = None) -> int:
        """Link sources to the task, keeping the links that already exist."""
        _validate_task_id(task_id)
        unique_ids = set()
        for value in source_ids:
            if not valid_source_row_id(value):
                raise ValueError("Invalid source IDs")
            unique_ids.add(value)
        values = sorted(unique_ids)
        if not values:
            return 0
        async with self._get_owned_session(session) as db:
            task = await lock_source_owner(db, task_id)
            if task is None:
                return 0
            existing = await self._source_ids(db, task_id)
            # A sibling can lose its owner while we wait for a requested source.
            await self._lock_link_sources(db, task, sorted(set(values).union(existing)))
            added = sorted(set(values).difference(existing))
            if added:
                from sqlalchemy.dialects.postgresql import insert as pg_insert

                from app.services.planner.legacy_migration import compatibility_writer

                from ..scheduling.agent_task import agent_task_sources
                from .job_manager import JobManager

                await JobManager().delete_pending_for_task(db, tenant_id=task.tenant_id, task_id=task_id)
                await db.execute(
                    pg_insert(agent_task_sources)
                    .values([{"agent_task_id": task_id, "source_id": source_id} for source_id in added])
                    .on_conflict_do_nothing()
                )
                await compatibility_writer.refresh_agent(db, task)
            return len(values)

    @with_db_session
    async def get_sources(self, task_id: int, *, session: AsyncSession) -> list[int]:
        _validate_task_id(task_id)
        await require_schedule_storage(session)
        return await self._source_ids(session, task_id)

    async def _source_ids(self, session: AsyncSession, task_id: int) -> list[int]:
        """After admission, check every sibling without losing inactive history."""
        from ..collection.source import Source
        from ..scheduling.agent_task import agent_task_sources

        links = agent_task_sources.c
        rows = await (
            self.filter(session=session, id=task_id)
            .join(agent_task_sources, self.model.id == links.agent_task_id)
            .outerjoin(Source, (Source.id == links.source_id) & schedule_source_scope(self.model.tenant_id, task_id))
            .values(self.model.id, Source.id.label("available_id"))
            .order_by(links.source_id)
            .rows()
        )
        if any(source_id is None for _, source_id in rows):
            raise ValueError("A linked source is unavailable to this task")
        return [source_id for _, source_id in rows]
