"""Explicit access to historical fixtures, never registered on a runtime model."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.models.managers.base_manager import BaseManager
from scripts.migrations.agent_task import AgentTask
from scripts.migrations.schedule_commands import ScheduleChecks
from tests.shared.legacy_schedule_inputs import TaskInputsMixin

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


__all__ = ["AgentTask", "LegacySchedules", "schedule_rows"]


class LegacySchedules(ScheduleChecks, TaskInputsMixin, BaseManager):
    """Keep historical transactions under the real tenant and write guards."""

    def __init__(self):
        super().__init__(AgentTask)

    def _validate_create_fields(self, kwargs: dict[str, Any]) -> None:
        self._check_create_request(kwargs)
        self._validate_job_retention_schedule(kwargs.get("job_type"), kwargs.get("payload"), kwargs.get("cron_expr"))
        self._validate_task_plan_binding(
            kwargs.get("job_type"), kwargs.get("payload"), kwargs.get("cron_expr"), kwargs.get("agent_scenario_id")
        )

    async def _lock_and_validate_update(self, session: AsyncSession, instance_id: int, kwargs: dict[str, Any]):
        current = await self._lock_update_request(session, instance_id, kwargs)
        if current is None:
            return None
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
    async def _validate_scenario_binding(session, tenant_id: int, scenario_id: int | None) -> None:
        if scenario_id is None:
            return
        if type(scenario_id) is not int or not 0 < scenario_id <= 2_147_483_647:
            raise ValueError("Invalid scenario ID")
        from sqlalchemy import select

        from app.models.analysis.agent_scenario import AgentScenario

        identity = (
            await session.execute(
                select(AgentScenario.id)
                .where(AgentScenario.id == scenario_id, AgentScenario.tenant_id == tenant_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if identity is None:
            raise ValueError("Scenario is unavailable in this workspace")


schedule_rows = LegacySchedules()
