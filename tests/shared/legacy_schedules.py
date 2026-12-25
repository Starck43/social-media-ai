"""Explicit access to historical fixtures, never registered on a runtime model."""

from app.models.managers.base_manager import BaseManager
from app.models.scheduling.agent_task import AgentTask
from app.tasks.schedule_commands import ScheduleChecks


class LegacySchedules(ScheduleChecks, BaseManager):
    """Keep historical transactions under the real tenant and write guards."""

    def __init__(self):
        super().__init__(AgentTask)


schedule_rows = LegacySchedules()
