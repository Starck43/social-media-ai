"""Guards checker for bot action safety."""

from typing import Any, Optional, Protocol

from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.models.managers.bot_action_manager import BotActionManager
from app.tasks.schedule_storage import ScheduleRetired


class ActionLimits(Protocol):
    """The same three fields come from a worker snapshot or a scoped ledger lookup."""

    @property
    def id(self) -> int: ...

    @property
    def rate_limit_per_hour(self) -> int | None: ...

    @property
    def cooldown_seconds(self) -> int | None: ...


class GuardsChecker:
    """Checks guards before executing a bot action.

    Guards live on the task, not the scenario: whether to act on an analysis is a
    property of the run that produced it. `check()` therefore takes the task, and
    `check_for_action()` resolves it from an already-created action row (the agent
    chat path has a BotAction but no task in hand).

    Guards bound *how much* an automation may do:
    - rate_limit_per_hour: max actions per hour for the task
    - cooldown_seconds: min seconds between actions

    They deliberately do not decide *who* it may address: the retired
    blacklist/whitelist fields were removed instead of kept as a second,
    unexplained recipient policy.
    """

    def __init__(self, manager: Optional[BotActionManager] = None):
        self.manager = manager or BotActionManager()

    async def check(
        self,
        task: ActionLimits | None,
        target_user: Optional[str] = None,
    ) -> tuple[bool, Optional[str]]:
        """Check all guards for a task.

        Args:
                task: the task whose guards apply (None = an ad-hoc run with no
                        configuration, which is allowed through — there is nothing to check)
                target_user: kept for call-site compatibility; no guard reads it

        Returns:
                Tuple of (allowed: bool, reason: Optional[str])
        """
        # No task means no guards were configured for this run. Nothing to
        # enforce, and an ad-hoc manual run should not be blocked by a limit it
        # never opted into.
        if task is None:
            return True, None

        # Check rate limit. Counted per task, so two tasks sharing a scenario do
        # not spend one budget between them.
        if task.rate_limit_per_hour is not None:
            count = await self.manager.count_actions_in_window(agent_task_id=task.id, hours=1)
            if count >= task.rate_limit_per_hour:
                return False, f"Rate limit exceeded: {count}/{task.rate_limit_per_hour} per hour"

        # Check cooldown
        if task.cooldown_seconds:
            last_action_time = await self.manager.get_last_action_time(agent_task_id=task.id)
            if last_action_time:
                from datetime import datetime, timezone

                elapsed = (datetime.now(timezone.utc) - last_action_time).total_seconds()
                if elapsed < task.cooldown_seconds:
                    remaining = task.cooldown_seconds - elapsed
                    return False, f"Cooldown active: {remaining:.0f}s remaining"

        return True, None

    async def check_for_action(self, action: Any, target_user: Optional[str] = None) -> tuple[bool, Optional[str]]:
        """Check the live origin. A frozen reference can disprove a link but cannot restore one."""
        task_id = getattr(action, "agent_task_id", None)
        snapshot = getattr(action, "origin_snapshot", None)
        if snapshot is not None:
            if not isinstance(snapshot, dict):
                return False, "invalid_action_origin"
            issued = snapshot.get("agent_task_id")
            if type(issued) is not type(task_id) or issued != task_id:
                return False, "invalid_action_origin"
        if task_id is None:
            return True, None

        selected = current_tenant_id()
        tenant_id = getattr(action, "tenant_id", selected)
        if type(tenant_id) is not int or (tenant_id != selected and not is_bypass()):
            return False, "invalid_action_origin"
        # A platform read must still count only this action's workspace.
        with tenant_scope(tenant_id):
            try:
                limits = await self.manager.action_limits(task_id)
            except ScheduleRetired:
                return False, "retired_schedule_reference"
            if limits is None:
                return False, "unavailable_action_origin"
            return await self.check(limits, target_user=target_user)


guards_checker = GuardsChecker()
