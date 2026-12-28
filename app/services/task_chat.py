"""Server-resolved task conversation scope for the shared web chat.

Everything the browser sends about the selected conversation is a selector only.
This module answers three questions for the caller, in the current workspace and
for the authenticated actor:

- may this actor use AI chat at all (`ai_chat_available`);
- may this actor read the task conversation, and may they delegate new work in
  it right now (`open_task_chat`);
- which agent session renders it (`conversation`, allocated on the first send).

An open task permits a setup conversation, including after a scenario has been
attached. Chatting never grants execution or payment authority: the existing
tool confirmation and run admission gates still apply. Closed tasks keep their
private history read-only.

The binding itself lives in `TaskChatBinding`; the transcript stays in the
existing agent session and message tables.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access_catalog import workspace_grants
from app.core.database import with_db_session
from app.core.permissions import get_current_user
from app.core.pii import PIIError, decrypt_pii
from app.core.tenant_context import current_tenant_id
from app.models import AgentScenario, Task, TaskPlanRevision, TenantUser
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerUnavailable
from app.types import ActionType

WEB_CHANNEL = "web"
TASK_CHAT_PREFIX = "task:"
MAIN_TITLE = "Основной чат"

OPEN_STATUSES = frozenset({"todo", "in_progress"})

DENIED_REASONS = frozenset(
    {
        "ai_chat_denied",
        "task_unavailable",
        "task_closed",
        "conversation_unavailable",
        "scenario_attached",
    }
)


class TaskChatDenied(PermissionError):
    """Fail-closed refusal with a stable reason code for the UI."""

    def __init__(self, reason: str = "task_unavailable") -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class TaskChatAction:
    """What a task card may offer, and what the drawer will talk about.

    `available` means this actor may hold the conversation: true for any open
    task, with or without a scenario. `delegation` means the agent may be
    handed the execution right now, which needs an attached scenario.
    A closed or deleted task has neither: its dialog is removed with the work.
    """

    available: bool
    task_id: int
    title: str = ""
    delegation: bool = False
    work_status: str = ""
    scenario_id: int | None = None
    scenario_name: str = ""
    step: str = ""
    reason: str = ""


@dataclass(frozen=True)
class ChatScope:
    """One authorized conversation, already resolved on the server."""

    kind: str  # "main" | "task"
    title: str
    session_id: int | None
    task_id: int | None = None
    scenario_id: int | None = None
    scenario_name: str = ""
    step: str = ""
    delegation: bool = True
    reason: str = ""

    @property
    def is_task(self) -> bool:
        return self.kind == "task"


def task_chat_actor_id(user_id: int, task_id: int) -> str:
    """Session chat id owned by one actor, independent of the request selector.

    The task id alone is not enough: the session key is workspace-scoped, so two
    members of the same workspace would otherwise share one transcript.
    """
    return f"{TASK_CHAT_PREFIX}{task_id}:{user_id}"


def _may_view_scenario(role: str | None) -> bool:
    """Scenario name and step are metadata behind agentscenario:VIEW."""
    return ("agentscenario", ActionType.VIEW) in workspace_grants(role)


def _latest_definition(stored: TaskPlanRevision):
    """Decode one immutable revision; a broken snapshot is not usable."""
    definition = json.loads(decrypt_pii(stored.definition_encrypted))
    plan = parse_execution_plan(json.dumps(definition["plan"], ensure_ascii=False, separators=(",", ":")))
    return plan, definition.get("methodology") or {}


async def _ai_chat_available(session: AsyncSession) -> bool:
    """Effective workspace AI access: owner, or an enabled active member."""
    tenant_id = current_tenant_id()
    actor = get_current_user()
    if type(tenant_id) is not int or tenant_id <= 0 or actor is None or not actor.is_active:
        return False
    member = await session.scalar(
        select(TenantUser).where(
            TenantUser.tenant_id == tenant_id,
            TenantUser.user_id == actor.id,
            TenantUser.is_active.is_(True),
        )
    )
    return bool(member is not None and (member.is_owner or member.ai_chat_enabled))


async def _attached_scenario(session: AsyncSession, identity: tuple, task_id: int) -> tuple[int | None, str, str]:
    """The scenario attached to the task's current plan, if any.

    Attachment is a fact about the plan, not about the viewer: a configured but
    unavailable scenario (inactive, missing snapshot, deleted) still counts as
    attached, and a revision this code cannot decode counts as attached too.
    With several agent steps the last LLM step (the one producing the artifact)
    names the attached scenario for display.
    """
    stored = await session.scalar(
        select(TaskPlanRevision)
        .where(TaskPlanRevision.tenant_id == identity[0], TaskPlanRevision.task_id == task_id)
        .order_by(TaskPlanRevision.revision.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if stored is None:
        return None, "", ""
    try:
        plan, methodology = _latest_definition(stored)
        steps = [step for step in plan.steps if step.scenario_id is not None]
    except (ExecutionPlanError, PIIError, ValueError, KeyError, TypeError):
        return -1, "", ""
    if not steps:
        return None, "", ""
    step = steps[-1]
    scenario_id = int(step.scenario_id)
    scenario_name = str(
        await session.scalar(
            select(AgentScenario.name).where(AgentScenario.tenant_id == identity[0], AgentScenario.id == scenario_id)
        )
        or ""
    )
    if not scenario_name:
        snapshot = (methodology.get("scenarios") or {}).get(str(scenario_id)) or {}
        scenario_name = str(snapshot.get("name") or "")
    return scenario_id, scenario_name, str(step.name or "")


async def _open_task_chat(session: AsyncSession, task_id: int) -> TaskChatAction:
    """What this task offers: a conversation, and separately a run to delegate.

    Two independent questions, and they must not be confused:

    - `available` — may this actor talk about the task at all. Any open task
      has a conversation, whether or not a scenario is attached: the chat is
      how the owner asks questions and shapes the task.
    - `delegation` — may the agent be handed the *execution* of the task right
      now. That needs something to execute, so it requires an attached
      scenario. Without one the button has no work behind it.

    A closed or deleted task has no conversation: its dialog is removed with
    the work, so a stale drawer cannot outlive the task it belongs to.
    """
    actor = get_current_user()
    title = ""
    try:
        if actor is None or not await _ai_chat_available(session):
            return TaskChatAction(False, task_id, reason="ai_chat_denied")
        identity = await task_service._actor(session, ActionType.VIEW)
        task = await task_service._task(session, task_id, identity, lock=False)
        if task.deleted_at is not None:
            return TaskChatAction(False, task_id, reason="task_unavailable")
        title = str(task.title_encrypted or "")
        scenario_id, scenario_name, step = await _attached_scenario(session, identity, task.id)
        attached = scenario_id is not None
        if attached and not _may_view_scenario(identity[2]):
            # Scenario metadata remains private even when the chat is available.
            scenario_id, scenario_name, step = None, "", ""
        open_work = task.status in OPEN_STATUSES
        return TaskChatAction(
            open_work,
            task.id,
            title,
            delegation=open_work and attached and await task_service.can_run(session, task, identity),
            work_status=str(task.status or ""),
            scenario_id=scenario_id,
            scenario_name=scenario_name,
            step=step,
            reason="" if open_work else "task_closed",
        )
    except (PermissionError, PlannerUnavailable, ExecutionPlanError, PIIError, ValueError, KeyError, TypeError):
        # A missing right gets one answer: the conversation is not offered.
        return TaskChatAction(False, task_id, title, reason="task_unavailable")


def _task_scope(action: TaskChatAction, session_id: int | None) -> ChatScope:
    return ChatScope(
        "task",
        action.title,
        session_id,
        task_id=action.task_id,
        scenario_id=action.scenario_id,
        scenario_name=action.scenario_name,
        step=action.step,
        delegation=action.delegation,
        reason=action.reason,
    )


async def _main_session_id(session: AsyncSession) -> int | None:
    """The existing global session for this actor; reading never creates it."""
    from app.models.agent.agent_session import AgentSession

    actor = get_current_user()
    if actor is None:
        return None
    return await session.scalar(
        select(AgentSession.id).where(
            AgentSession.channel == WEB_CHANNEL,
            AgentSession.chat_id == str(actor.id),
            AgentSession.tenant_id == current_tenant_id(),
        )
    )


class TaskChatService:
    """Read-time eligibility and first-send allocation for task conversations."""

    @with_db_session
    async def ai_chat_available(self, *, session: AsyncSession | None = None) -> bool:
        return await _ai_chat_available(session)

    @with_db_session
    async def open_task_chat(self, task_id: int, *, session: AsyncSession | None = None) -> TaskChatAction:
        return await _open_task_chat(session, task_id)

    @with_db_session
    async def conversation(self, task_id: int | None = None, *, session: AsyncSession | None = None) -> ChatScope:
        """Resolve the selected conversation without creating any row.

        The main conversation keeps its historical session id; a task
        conversation exists only after this actor's first send allocated it.
        """
        if task_id is None:
            return ChatScope("main", MAIN_TITLE, await _main_session_id(session))
        action = await _open_task_chat(session, task_id)
        if not action.available:
            raise TaskChatDenied(action.reason)
        binding = await _binding_for(task_id)
        return _task_scope(action, binding.session_id if binding is not None else None)

    async def _panel_actor(self, session, user_id):
        identity = await task_service.action_actor(session, ActionType.VIEW, member_channel="web")
        if identity[1] != user_id or not await _ai_chat_available(session):
            raise PermissionError("task_chat_denied")
        return identity

    @with_db_session
    async def picker_page(self, user_id, *, search, offset, limit, session=None):
        """Scan one visible window. Encrypted titles cannot be searched with SQL LIKE."""
        tenant, actor, role = await self._panel_actor(session, user_id)
        ids = list(
            await session.scalars(
                select(Task.id)
                .where(Task.tenant_id == tenant, task_service.visibility(actor, role), Task.status.in_(OPEN_STATUSES))
                .order_by(Task.id.desc())
                .offset(offset)
                .limit(limit + 1)
            )
        )
        needle = search.strip().casefold()
        items = []
        for task_id in ids[:limit]:
            action = await _open_task_chat(session, task_id)
            if action.available and needle in action.title.casefold():
                items.append({"id": f"task:{task_id}", "name": action.title[:160]})
        return items, len(ids) > limit

    @with_db_session
    async def recent_runs(self, user_id, *, session=None):
        """Show only a visible task title and its newest run. No legacy job controls."""
        from sqlalchemy import func

        from app.models.planner.task_run import TaskRun

        tenant, actor, role = await self._panel_actor(session, user_id)
        latest = (
            select(func.max(TaskRun.id).label("run_id"))
            .where(TaskRun.tenant_id == tenant)
            .group_by(TaskRun.task_id)
            .subquery()
        )
        rows = await session.execute(
            select(Task.id, Task.title_encrypted, TaskRun.id, TaskRun.status)
            .join(TaskRun, and_(TaskRun.tenant_id == Task.tenant_id, TaskRun.task_id == Task.id))
            .join(latest, latest.c.run_id == TaskRun.id)
            .where(Task.tenant_id == tenant, task_service.visibility(actor, role))
            .order_by(TaskRun.id.desc())
            .limit(5)
        )
        return [
            {"id": f"run:{run}", "name": title[:160], "status": status, "task_url": f"/web/tasks/{task}"}
            for task, title, run, status in rows
        ]

    @with_db_session
    async def list_task_conversations(
        self, *, limit: int = 20, before: int | None = None, session: AsyncSession | None = None
    ) -> list[dict]:
        items, _ = await self.task_conversation_page(limit=limit, before=before, session=session)
        return items

    @with_db_session
    async def task_conversation_page(
        self, *, limit: int = 20, before: int | None = None, session: AsyncSession | None = None
    ) -> tuple[list[dict], int | None]:
        """Prefer existing conversations and authorize at most one bounded window."""
        from app.models import TaskChatBinding

        identity = await task_service._actor(session, ActionType.VIEW)
        has_history = TaskChatBinding.task_id.is_not(None)
        rows = await session.execute(
            select(Task.id, has_history)
            .outerjoin(
                TaskChatBinding,
                and_(
                    TaskChatBinding.tenant_id == Task.tenant_id,
                    TaskChatBinding.task_id == Task.id,
                    TaskChatBinding.user_id == identity[1],
                ),
            )
            .where(
                Task.tenant_id == identity[0],
                Task.deleted_at.is_(None),
                task_service.visibility(identity[1], identity[2]),
                # A closed task has no conversation: its dialog is removed with
                # the work, so only open tasks are listed.
                Task.status.in_(OPEN_STATUSES),
                *([has_history, Task.id < before] if before is not None else []),
            )
            .order_by(has_history.desc(), Task.id.desc())
            .limit(limit + 1)
        )
        candidates = rows.all()
        # Advance over the scanned window even if every per-task recheck fails.
        more = len(candidates) > limit and candidates[limit][1]
        anchor = candidates[limit - 1][0] if limit > 0 and more else None
        items = []
        for task_id, bound in candidates[:limit]:
            action = await _open_task_chat(session, task_id)
            if action.available:
                items.append(
                    {
                        "saved": bool(bound),
                        "task_id": action.task_id,
                        "title": action.title,
                        "scenario_name": action.scenario_name,
                        "step": action.step,
                        "delegation": action.delegation,
                        "reason": action.reason,
                    }
                )
        return items, anchor

    @with_db_session
    async def ensure_task_conversation(self, task_id: int, *, session: AsyncSession | None = None) -> ChatScope:
        """Allocate this actor's task conversation once, on the first send.

        Send-time recheck: the task must still be open and this actor must still
        hold AI and task rights. Delegation of execution is a separate gate —
        a task without a scenario still has a conversation, it just has no run
        to hand over.
        """
        action = await _open_task_chat(session, task_id)
        if not action.available:
            raise TaskChatDenied(action.reason)
        actor = get_current_user()
        if actor is None:
            raise TaskChatDenied("ai_chat_denied")
        binding = await _binding_for(task_id)
        if binding is not None:
            return _task_scope(action, binding.session_id)
        session_id = await _allocate_session(actor.id, task_id)
        if session_id is None:
            raise TaskChatDenied("conversation_unavailable")
        return _task_scope(action, session_id)


async def _binding_for(task_id: int):
    from app.models.managers.task_chat_manager import task_chat_bindings

    actor = get_current_user()
    if actor is None:
        return None
    return await task_chat_bindings.get_for(user_id=actor.id, task_id=task_id)


async def discard_task_conversations(session: AsyncSession, task_id: int) -> int:
    """Remove every dialog bound to this task, for every actor.

    A closed or deleted task has no conversation left to hold: the dialog goes
    with the work, so it cannot linger in a sidebar or a stale drawer. The
    transcript rows belong to the bound agent sessions and go with them.
    Returns how many bindings were removed.
    """
    from sqlalchemy import delete as sql_delete

    from app.models import AgentSession, TaskChatBinding

    session_ids = list(
        await session.scalars(
            select(TaskChatBinding.session_id).where(
                TaskChatBinding.tenant_id == current_tenant_id(),
                TaskChatBinding.task_id == task_id,
            )
        )
    )
    if not session_ids:
        return 0
    await session.execute(
        sql_delete(TaskChatBinding).where(
            TaskChatBinding.tenant_id == current_tenant_id(),
            TaskChatBinding.task_id == task_id,
        )
    )
    await session.execute(
        sql_delete(AgentSession).where(
            AgentSession.tenant_id == current_tenant_id(),
            AgentSession.id.in_(session_ids),
        )
    )
    return len(session_ids)


async def _allocate_session(actor_id: int, task_id: int) -> int | None:
    """Allocate the deterministic task session and its binding, converging on a race.

    Both steps own their own transaction. The chat id is deterministic per
    (workspace, actor, task), so concurrent first sends resolve to the same
    session row and then to the same committed binding.
    """
    from app.models.managers.agent_session_manager import agent_sessions
    from app.models.managers.task_chat_manager import task_chat_bindings

    agent_session = await agent_sessions.get_or_create(
        channel=WEB_CHANNEL, chat_id=task_chat_actor_id(actor_id, task_id)
    )
    if agent_session is None:
        return None
    binding = await task_chat_bindings.get_or_create(user_id=actor_id, task_id=task_id, session_id=agent_session.id)
    return binding.session_id if binding is not None else None


task_chat_service = TaskChatService()

__all__ = [
    "ChatScope",
    "MAIN_TITLE",
    "TaskChatAction",
    "TaskChatDenied",
    "TaskChatService",
    "discard_task_conversations",
    "task_chat_actor_id",
    "task_chat_service",
]
