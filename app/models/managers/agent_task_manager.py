from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from app.core.database import with_db_session
from app.core.permissions import require_permission
from app.services.collection.schedule_sources import (
    add_schedule_sources,
    get_schedule_sources,
    lock_schedule_for_mutation,
)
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
        return await lock_schedule_for_mutation(session, task_id)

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

    # Old callers keep the same entry points until the schedule model retires.
    add_sources = staticmethod(add_schedule_sources)
    get_sources = staticmethod(get_schedule_sources)
