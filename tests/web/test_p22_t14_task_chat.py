"""P22-T14: task conversations are private, allocated once and access-checked.

The suite runs on an isolated PostgreSQL schema. It covers the server-resolved
binding (eligibility, read-without-rows, first-send allocation, convergence) and
the runtime rule that a task session belongs to exactly one actor.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select

from app.agent.identity import RuntimeIdentity, session_matches_conversation
from app.core.config import settings
from app.core.database import async_session_maker
from app.models import AgentMessage, AgentScenario, AgentSession, TaskChatBinding, TenantUser
from app.services import task_execution_plans
from app.services.execution_plan_contracts import map_social_plan
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_chat import (
    TaskChatDenied,
    task_chat_actor_id,
    task_chat_service,
)
from app.services.task_editor_drafts import MARKER, read_draft, save_draft
from tests.planner.test_p22_t01_task_identity_db import actor, task_world  # noqa: F401
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


def _social_plan(scenario_id: int | None) -> str:
    return map_social_plan(
        {
            "task_plan": {
                "source_scope": "discovery",
                "collection": {"queries": ["synthetic topic"]},
                "scenario_id": scenario_id,
                "trigger": {"type": "schedule", "cron": "0 9 * * *"},
                "vk_access": {"mode": "api"},
            },
            "collect_before_analyze": True,
        },
        job_type="analyze",
    ).model_dump_json()


def _collect_plan() -> str:
    """A plan with no analysis step: nothing references an agent scenario."""
    return map_social_plan(
        {
            "task_plan": {
                "source_scope": "discovery",
                "collection": {"queries": ["synthetic topic"]},
                "trigger": {"type": "schedule", "cron": "0 9 * * *"},
                "vk_access": {"mode": "api"},
            }
        },
        job_type="collect",
    ).model_dump_json()


async def _scenario(tenant_id: int, name: str = "Synthetic scenario") -> AgentScenario:
    async with async_session_maker() as session, session.begin():
        scenario = AgentScenario(tenant_id=tenant_id, name=name, base_prompt="Synthetic method")
        session.add(scenario)
        await session.flush()
        return scenario


async def _bound_task(scenario_id: int, title: str = "Synthetic task") -> int:
    async with async_session_maker() as session:
        plan = _social_plan(scenario_id)
    task = await task_service.create(CreateTask(title=title, visibility="workspace"))
    await task_execution_plans.execution_plan_service.publish(task.id, task.version, plan)
    return task.id


async def _rows(table) -> int:
    async with async_session_maker() as session:
        return int(await session.scalar(select(func.count()).select_from(table)) or 0)


async def _session_chat_ids() -> list[str]:
    async with async_session_maker() as session:
        rows = await session.scalars(select(AgentSession.chat_id).where(AgentSession.channel == "web"))
        return list(rows)


@pytest.fixture(autouse=True)
def allow_dynamic_sources(monkeypatch):
    """No live provider in this suite: discovery access is a local double."""

    async def allow(*args, **kwargs):
        return SimpleNamespace(allowed=True)

    monkeypatch.setattr(task_execution_plans, "check_canonical_read_access", allow)


async def test_an_open_task_without_scenario_keeps_its_dialog_but_has_no_run(task_world, monkeypatch):  # noqa: F811
    """The contract: any open task has a conversation; a run needs a scenario."""
    require_isolated_schema()
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    world = task_world
    with actor(world, 0):
        task = await task_service.create(CreateTask(title="No scenario yet"))
        action = await task_chat_service.open_task_chat(task.id)
        assert action.available is True, "the dialog is always available on an open task"
        assert action.delegation is False, "nothing to execute without a scenario"
        assert action.scenario_name == ""
        assert action.reason == ""

        # Reading the empty conversation allocates nothing.
        before_bindings = await _rows(TaskChatBinding)
        read = await task_chat_service.conversation(task.id)
        assert read.session_id is None
        assert await _rows(TaskChatBinding) == before_bindings

        # A catalog scenario that is not attached to this task changes nothing.
        await _scenario(world.tenants[0].id)
        assert (await task_chat_service.open_task_chat(task.id)).delegation is False

        # The dialog itself is still allocated on the first send.
        first = await task_chat_service.ensure_task_conversation(task.id)
        assert first.session_id is not None
        assert await _rows(TaskChatBinding) == before_bindings + 1


async def test_attached_scenario_keeps_the_conversation_and_enables_delegation(task_world, monkeypatch):  # noqa: F811
    require_isolated_schema()
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    world = task_world
    tenant_id = world.tenants[0].id
    with actor(world, 0):
        task = await task_service.create(CreateTask(title="Delegated before planning"))
        session = await task_chat_service.ensure_task_conversation(task.id)

        scenario = await _scenario(tenant_id)
        await task_execution_plans.execution_plan_service.publish(task.id, task.version, _social_plan(scenario.id))

        action = await task_chat_service.open_task_chat(task.id)
        assert action.available is True, "an open task always has its conversation"
        assert action.delegation is True, "an attached scenario is exactly what may be executed"
        assert action.reason == ""
        assert action.scenario_id == scenario.id
        assert action.scenario_name == scenario.name

        # The conversation stays usable after the plan is published.
        assert (await task_chat_service.ensure_task_conversation(task.id)).session_id == session.session_id

        read = await task_chat_service.conversation(task.id)
        assert read.session_id == session.session_id
        tabs = await task_chat_service.list_task_conversations()
        assert [(item["task_id"], item["delegation"]) for item in tabs] == [(task.id, True)]

        # A revision without an analysis step keeps the dialog and drops the run.
        await task_execution_plans.execution_plan_service.publish(task.id, task.version + 1, _collect_plan())
        restored = await task_chat_service.open_task_chat(task.id)
        assert restored.available is True
        assert restored.delegation is False, "nothing to execute without a scenario"
        assert await _rows(TaskChatBinding) >= 1
        assert (await task_chat_service.ensure_task_conversation(task.id)).session_id == session.session_id


async def test_closing_work_removes_the_dialog_with_the_task(task_world, monkeypatch):  # noqa: F811
    require_isolated_schema()
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    world = task_world
    with actor(world, 0):
        task = await task_service.create(CreateTask(title="Delegated then closed"))
        await task_chat_service.ensure_task_conversation(task.id)

        from app.services.planner.contracts import TaskUpdate

        await task_service.complete(task.id, task.version)

        action = await task_chat_service.open_task_chat(task.id)
        assert action.available is False, "a closed task has no conversation"
        assert action.delegation is False
        assert action.reason == "task_closed"
        assert action.work_status == "done"
        with pytest.raises(TaskChatDenied, match="task_closed"):
            await task_chat_service.ensure_task_conversation(task.id)
        with pytest.raises(TaskChatDenied, match="task_closed"):
            await task_chat_service.conversation(task.id)

        # Cancelling is closed work too: the dialog goes with it.
        cancelled = await task_service.create(CreateTask(title="Delegated then cancelled"))
        await task_chat_service.ensure_task_conversation(cancelled.id)
        await task_service.update(
            cancelled.id, TaskUpdate(expected_version=cancelled.version, scope="occurrence", status="cancelled")
        )
        cancelled_action = await task_chat_service.open_task_chat(cancelled.id)
        assert cancelled_action.available is False
        assert cancelled_action.reason == "task_closed"
        with pytest.raises(TaskChatDenied, match="task_closed"):
            await task_chat_service.conversation(cancelled.id)


async def test_binding_is_allocated_once_on_first_send_and_read_creates_no_rows(task_world, monkeypatch):  # noqa: F811
    require_isolated_schema()
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    world = task_world
    with actor(world, 0):
        task = await task_service.create(CreateTask(title="Allocated once"))
        before_sessions = await _rows(AgentSession)
        before_bindings = await _rows(TaskChatBinding)

        action = await task_chat_service.open_task_chat(task.id)
        assert action.available is True
        assert action.delegation is False, "no scenario, no run to hand over"

        read = await task_chat_service.conversation(task.id)
        assert read.is_task is True
        assert read.session_id is None
        assert await _rows(AgentSession) == before_sessions
        assert await _rows(TaskChatBinding) == before_bindings

        first = await task_chat_service.ensure_task_conversation(task.id)
        assert first.session_id is not None
        second = await task_chat_service.ensure_task_conversation(task.id)
        assert second.session_id == first.session_id
        assert await _rows(TaskChatBinding) == before_bindings + 1
        assert task_chat_actor_id(world.users[0].id, task.id) in await _session_chat_ids()

        # The main conversation is not the task conversation.
        assert (await task_chat_service.conversation()).session_id != first.session_id


async def _demote_to_member(tenant_id: int, user_id: int, *, ai_chat: bool, role: str = "analyst") -> None:
    """Give a fixture membership a non-owner workspace role (fixtures seed 'owner')."""
    from app.models import WorkspaceRole

    async with async_session_maker() as session, session.begin():
        role_id = await session.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == role))
        membership = await session.scalar(
            select(TenantUser).where(TenantUser.tenant_id == tenant_id, TenantUser.user_id == user_id)
        )
        membership.role_id = role_id
        membership.ai_chat_enabled = ai_chat


async def test_two_members_with_access_get_separate_private_conversations(task_world, monkeypatch):  # noqa: F811
    require_isolated_schema()
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    world = task_world
    tenant_id = world.tenants[0].id
    async with async_session_maker() as session, session.begin():
        membership = await session.scalar(
            select(TenantUser).where(TenantUser.tenant_id == tenant_id, TenantUser.user_id == world.users[1].id)
        )
        membership.ai_chat_enabled = True

    with actor(world, 0):
        task = await task_service.create(CreateTask(title="Shared workspace task", visibility="workspace"))
        owner_scope = await task_chat_service.ensure_task_conversation(task.id)
        task_id = task.id

    with actor(world, 1):
        member_scope = await task_chat_service.ensure_task_conversation(task_id)
        assert member_scope.session_id is not None
        assert member_scope.session_id != owner_scope.session_id
        assert task_chat_actor_id(world.users[1].id, task_id) not in (task_chat_actor_id(world.users[0].id, task_id),)
        async with async_session_maker() as session:
            owner_chat = await session.get(AgentSession, owner_scope.session_id)
            assert owner_chat.chat_id == task_chat_actor_id(world.users[0].id, task_id)

    async with async_session_maker() as session:
        bindings = await session.scalars(
            select(TaskChatBinding).where(TaskChatBinding.tenant_id == tenant_id, TaskChatBinding.task_id == task_id)
        )
        assert len(list(bindings)) == 2


async def test_member_without_ai_chat_is_denied_even_with_task_access(task_world, monkeypatch):  # noqa: F811
    require_isolated_schema()
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    world = task_world
    tenant_id = world.tenants[0].id

    with actor(world, 0):
        task = await task_service.create(CreateTask(title="Member visibility task", visibility="workspace"))
        task_id = task.id

    # User 1 is an active member without effective AI chat access.
    await _demote_to_member(tenant_id, world.users[1].id, ai_chat=False)
    with actor(world, 1):
        action = await task_chat_service.open_task_chat(task_id)
        assert action.available is False
        assert action.reason == "ai_chat_denied"
        with pytest.raises(TaskChatDenied, match="ai_chat_denied"):
            await task_chat_service.ensure_task_conversation(task_id)

    # With chat access the same workspace task becomes readable, and the
    # member's private transcript is their own. A run still needs a scenario.
    await _demote_to_member(tenant_id, world.users[1].id, ai_chat=True)
    with actor(world, 1):
        action = await task_chat_service.open_task_chat(task_id)
        assert action.available is True
        assert action.delegation is False, "no scenario attached to this task"
        own = await task_chat_service.ensure_task_conversation(task_id)
        assert own.session_id is not None

    # A private task of the owner stays invisible to the member.
    with actor(world, 0):
        private = await task_service.create(CreateTask(title="Owner only", visibility="private"))
    with actor(world, 1):
        assert (await task_chat_service.open_task_chat(private.id)).available is False


async def test_scenario_labels_need_scenario_rights_but_history_does_not(task_world, monkeypatch):  # noqa: F811
    """Analyst and Viewer may read their conversation, not the scenario labels."""
    require_isolated_schema()
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    world = task_world
    tenant_id = world.tenants[0].id
    async with async_session_maker() as session, session.begin():
        membership = await session.scalar(
            select(TenantUser).where(TenantUser.tenant_id == tenant_id, TenantUser.user_id == world.users[1].id)
        )
        membership.ai_chat_enabled = True

    with actor(world, 0):
        task = await task_service.create(CreateTask(title="Dialog before the plan", visibility="workspace"))
        scenario = await _scenario(tenant_id, "Секретный сценарий")

    # The member talks first, while the task has no attached scenario.
    await _demote_to_member(tenant_id, world.users[1].id, ai_chat=True, role="analyst")
    with actor(world, 1):
        member_session = await task_chat_service.ensure_task_conversation(task.id)
        assert member_session.session_id is not None

    with actor(world, 0):
        await task_execution_plans.execution_plan_service.publish(task.id, task.version, _social_plan(scenario.id))

    for role in ("analyst", "viewer"):
        await _demote_to_member(tenant_id, world.users[1].id, ai_chat=True, role=role)
        with actor(world, 1):
            action = await task_chat_service.open_task_chat(task.id)
            assert action.available is True, f"{role} keeps an authorized history"
            assert action.delegation is True, f"{role} may continue setup chat"
            assert action.reason == ""
            assert (action.scenario_id, action.scenario_name, action.step) == (None, "", "")
            scope = await task_chat_service.conversation(task.id)
            assert scope.session_id == member_session.session_id
            assert scope.scenario_name == "" and scope.step == ""
            assert (await task_chat_service.ensure_task_conversation(task.id)).session_id == member_session.session_id
            tabs = await task_chat_service.list_task_conversations()
            entry = next(item for item in tabs if item["task_id"] == task.id)
            assert entry["scenario_name"] == "" and entry["step"] == ""

    # A workspace owner has AgentScenario:VIEW and still sees the labels.
    with actor(world, 0):
        action = await task_chat_service.open_task_chat(task.id)
        assert action.scenario_name == "Секретный сценарий"
        assert action.step


async def test_conversation_picker_lists_open_tasks_and_drops_closed_ones(task_world, monkeypatch):  # noqa: F811
    require_isolated_schema()
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    world = task_world
    with actor(world, 0):
        old = await task_service.create(CreateTask(title="Existing history", visibility="workspace"))
        existing = await task_chat_service.ensure_task_conversation(old.id)
        candidates = [
            await task_service.create(CreateTask(title=f"New task {index}", visibility="workspace"))
            for index in range(5)
        ]

        # An open task keeps its dialog in the picker.
        tabs = await task_chat_service.list_task_conversations(limit=3)
        assert [item["task_id"] for item in tabs] == [old.id, candidates[-1].id, candidates[-2].id]
        assert tabs[0]["delegation"] is False, "no scenario, no run"
        assert (await task_chat_service.conversation(old.id)).session_id == existing.session_id

        # Closing the task removes its dialog from the picker entirely.
        await task_service.complete(old.id, old.version)
        after = await task_chat_service.list_task_conversations(limit=3)
        assert old.id not in [item["task_id"] for item in after]


async def test_conversation_picker_caps_eligibility_checks_even_when_rows_are_skipped(
    task_world, monkeypatch
):  # noqa: F811
    from app.services import task_chat

    require_isolated_schema()
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    checked = []

    async def unavailable(_session, task_id):
        checked.append(task_id)
        return task_chat.TaskChatAction(False, task_id, reason="task_unavailable")

    world = task_world
    with actor(world, 0):
        bound = [
            await task_service.create(CreateTask(title=f"Conversation {index}", visibility="workspace"))
            for index in range(3)
        ]
        for task in bound:
            await task_chat_service.ensure_task_conversation(task.id)
        for index in range(3):
            await task_service.create(CreateTask(title=f"Candidate {index}", visibility="workspace"))

        monkeypatch.setattr(task_chat, "_open_task_chat", unavailable)
        assert await task_chat_service.list_task_conversations(limit=3) == []
        assert checked == [task.id for task in reversed(bound)]


async def test_task_surface_separates_the_dialog_from_the_run(task_world, monkeypatch):  # noqa: F811
    require_isolated_schema()
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    from app.services.workspace.task_surface import canonical_task_actions

    world = task_world
    tenant_id = world.tenants[0].id

    def _refs(surface, reference):
        return [a for a in surface["actions"] if a["reference"] == reference]

    # Without a scenario the task has a dialog but nothing to hand over.
    with actor(world, 0):
        plain = await task_service.create(CreateTask(title="Задача без сценария", visibility="workspace"))
        plain_id = plain.id
        surface = await canonical_task_actions(plain_id)
    dialogs = _refs(surface, "open_task_chat")
    assert len(dialogs) == 1, "an open task always has its conversation"
    assert dialogs[0]["label"] == "Чат с агентом"
    assert dialogs[0]["conversation"] == f"task:{plain_id}"
    assert dialogs[0]["href"] == f"/web/chat?conversation=task:{plain_id}"
    assert not _refs(surface, "delegate_task"), "nothing to execute without a scenario"

    # A scenario is what makes the run delegable; the dialog stays.
    with actor(world, 0):
        scenario = await _scenario(tenant_id)
        await task_execution_plans.execution_plan_service.publish(plain_id, plain.version, _social_plan(scenario.id))
        surface = await canonical_task_actions(plain_id)
    assert len(_refs(surface, "open_task_chat")) == 1
    delegated = _refs(surface, "delegate_task")
    assert len(delegated) == 1, "an attached scenario is what may be executed"
    assert delegated[0]["label"] == "Поручить агенту"
    assert delegated[0]["scenario"] == scenario.name

    # Closed work has neither: the dialog goes with the task.
    with actor(world, 0):
        done = await task_service.create(CreateTask(title="Закрытая задача", visibility="workspace"))
        await task_service.complete(done.id, done.version)
        surface = await canonical_task_actions(done.id)
    assert not _refs(surface, "open_task_chat")
    assert not _refs(surface, "delegate_task")


async def test_runtime_rules_keep_task_sessions_bound_to_their_actor():
    identity = RuntimeIdentity(
        tenant_id=1,
        user_id=7,
        membership_id=3,
        channel="web",
        chat_id="7",
        external_user_id="7",
        membership_role_id=1,
        user_role_id=1,
        is_owner=True,
        user=SimpleNamespace(),
        ai_chat_enabled=True,
    )
    own = SimpleNamespace(id=11, tenant_id=1, channel="web", chat_id=task_chat_actor_id(7, 42), is_active=True)
    other = SimpleNamespace(id=12, tenant_id=1, channel="web", chat_id=task_chat_actor_id(8, 42), is_active=True)
    main = SimpleNamespace(id=13, tenant_id=1, channel="web", chat_id="7", is_active=True)
    foreign_tenant = SimpleNamespace(
        id=14, tenant_id=2, channel="web", chat_id=task_chat_actor_id(7, 42), is_active=True
    )
    assert session_matches_conversation(own, identity) is True
    assert session_matches_conversation(main, identity) is True
    assert session_matches_conversation(other, identity) is False
    assert session_matches_conversation(foreign_tenant, identity) is False


def test_global_chat_entry_and_compatible_app_entry_are_both_routed():
    """`/chat` is the global entry; `/chat` stays a compatible entry."""
    from app.main import app

    paths = set()

    def walk(routes):
        for route in routes:
            path = getattr(route, "path", None)
            if path:
                paths.add(path)
            elif hasattr(route, "original_router"):
                walk(getattr(route.original_router, "routes", []))

    from app.web import web_router
    from app.web.chat import router as chat_router

    walk(app.router.routes)
    assert "/chat" in paths
    assert "/chat/" in paths
    # Pages mount at the root; the middleware redirects the legacy `/app` prefix to `/web`.
    assert web_router.prefix == ""
    assert chat_router.prefix == "/chat"


def test_conversation_selector_and_in_place_switch_are_wired():
    """The sidebar names conversations; the server still decides who may read."""
    from pathlib import Path

    workspace = Path("app/web/templates/web/_chat_workspace.html").read_text()
    assert "data-chat-conversations" in workspace
    assert "selectConversation('main')" in workspace
    assert 'x-for="tab in conversationTabs"' in workspace
    assert (
        ':disabled="pending"' not in workspace.split("conversationTabs")[1].split("</template>")[0]
    ), "a running turn must not lock the picker"

    page = Path("app/web/templates/web/chat.html").read_text()
    assert "data-chat-conversation-line" in page
    assert "conversationBlocked()" in page, "an unavailable conversation cannot send"
    assert "data-chat-conversation-unavailable" in page, "a closed task has no dialog"
    # A task without a scenario is a normal conversation, not a read-only one:
    # the old "scenario attached" banner must not come back.
    assert "data-chat-conversation-readonly" not in page
    assert "__chatConversation" in page

    script = Path("app/static/js/chat.js").read_text()
    assert "conversationRequest" in script, "late answers need a request token"
    assert "token !== this.conversationRequest" in script
    assert "stillCurrent()" in script, "a turn from another conversation cannot write here"
    assert "this.sendToken += 1" in script, "a switch detaches from a running turn"
    assert "Дождитесь ответа агента, чтобы сменить разговор" not in script, "a switch is never refused"
    assert "'conversation': this.conversationParam()" in script
    assert "this.conversation?.available === false" in script, "only an unavailable dialog blocks sending"
    assert "conversation?.delegation === false" not in script, "a scenario-less task is still a conversation"
    assert "sessionStorage.setItem(this.draftKey()" in script, "drafts are per conversation"
    assert "this.messages = [];" in script, "the old transcript leaves the view while switching"
    assert "data-chat-conversation-loading" in page, "a switch has an explicit loading state"


def test_task_chat_drawer_embeds_the_shared_chat_page():
    """The drawer reuses `/chat`; it never renders a second transcript."""
    from app.web.deps import templates

    drawer = templates.env.get_template("web/_task_chat.html")
    html = drawer.render(
        chat_conversation={
            "value": "task:7",
            "title": "Задача",
            "href": "/chat?conversation=task:7",
            "scenario": "Сценарий",
            "step": "analyze",
            "available": True,
        }
    )
    assert 'data-task-chat-conversation="task:7"' in html
    assert "embedded=1" in html
    assert 'src="/chat?conversation=task:7&amp;embedded=1"' in html
    assert "шаг: analyze" in html
    assert "Сценарий" in html

    plain = drawer.render(
        chat_conversation={
            "value": "task:8",
            "title": "Задача без сценария",
            "href": "/chat?conversation=task:8",
            "available": True,
            "delegation": True,
        }
    )
    assert "Задача без сценария" in plain
    assert "шаг:" not in plain, "delegation carries no scenario step"

    assert drawer.render(chat_conversation={"available": False}).strip() == ""
    assert drawer.render(chat_conversation=None).strip() == ""


async def test_embedded_chat_page_denies_an_unbound_task_without_rows(monkeypatch):
    """The drawer loads the same page; an unreadable selection is refused."""
    import json
    import re
    import secrets

    from httpx import ASGITransport, AsyncClient

    from app.main import create_application
    from app.models import User
    from app.models.managers.tenant_manager import TenantUserManager
    from tests.shared.account_cleanup import purge_account

    application = create_application()
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://testserver", follow_redirects=True
    ) as client:
        username = f"TaskChat{secrets.token_hex(4)}"
        token = re.search(r'name="_csrf" value="([^"]+)"', (await client.get("/register")).text).group(1)
        registered = await client.post(
            "/register",
            data={
                "username": username,
                "email": f"{username}@example.com",
                "password": "secret-password-1",
                "workspace": "Task chat workspace",
                "_csrf": token,
            },
        )
        assert registered.status_code == 200
        user = await User.objects.get(username=username)
        tenant_id = (await TenantUserManager().web_memberships(user.id))[0].tenant_id
        try:
            before = await _rows(TaskChatBinding)
            embedded = await client.get("/chat?embedded=1")
            assert embedded.status_code == 200
            assert "chat-dock-container" not in embedded.text, "the drawer must not nest another dock"

            denied = await client.get(
                "/chat?conversation=task:999999",
                headers={"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"},
            )
            assert denied.status_code == 403
            payload = json.loads(denied.text)
            assert payload["code"] in {"task_unavailable", "scenario_unavailable"}
            assert payload["conversation"]["available"] is False
            assert await _rows(TaskChatBinding) == before, "a denied read creates nothing"
        finally:
            await purge_account(user.id)


def test_scope_payload_reports_delegation_and_read_only_history():
    """The browser gets both capabilities; the server decides what they mean."""
    from app.services.task_chat import ChatScope
    from app.web.chat import _scope_public

    open_scope = _scope_public(ChatScope("task", "Задача", None, task_id=3, delegation=True))
    assert open_scope["available"] is True and open_scope["delegation"] is True

    closed = _scope_public(ChatScope("task", "Задача", 5, task_id=3, delegation=False, reason="task_closed"))
    assert closed["available"] is True, "the reader may still read"
    assert closed["delegation"] is False
    assert closed["reason"] == "task_closed"


def test_task_topic_line_is_hidden_from_the_reader_but_not_lost():
    """The server-resolved topic informs the model; bubbles show the question."""
    from app.web.chat import _strip_task_topic

    prefix = "[Разговор по задаче: Задача | сценарий: Сценарий | шаг: analyze]\n"
    assert _strip_task_topic(prefix + "Вопрос") == "Вопрос"
    assert _strip_task_topic("Вопрос") == "Вопрос"
    assert _strip_task_topic(None) is None
    assert _strip_task_topic(prefix.rstrip("\n")) == prefix.rstrip("\n"), "a bare topic line stays"


async def test_editor_autosave_keeps_one_draft_snapshot_in_the_dialog(task_world, monkeypatch):  # noqa: F811
    """Autosave replaces its handoff instead of appending a copy per change."""
    require_isolated_schema()
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    world = task_world
    with actor(world, 0):
        task = await task_service.create(CreateTask(title="Autosaved draft"))
        await save_draft(task.id, task.version, {"queries": "first phrase"})
        await save_draft(task.id, task.version, {"queries": "second phrase"})

        scope = await task_chat_service.ensure_task_conversation(task.id)
        async with async_session_maker() as session:
            rows = list(
                await session.scalars(
                    select(AgentMessage).where(
                        AgentMessage.session_id == scope.session_id,
                        AgentMessage.role == "user",
                        AgentMessage.content.startswith(MARKER),
                    )
                )
            )
        assert len(rows) == 1, "the latest draft is a snapshot, not an append-only log"
        assert await read_draft(task.id) == {"queries": "second phrase"}


async def test_history_cursor_is_exclusive_and_private(task_world, monkeypatch):  # noqa: F811
    import json

    from fastapi import HTTPException

    from app.models.managers.agent_message_manager import agent_messages
    from app.web.chat import _older, _transcript, older_chat

    require_isolated_schema()
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    world = task_world
    request = SimpleNamespace(
        state=SimpleNamespace(
            web_perms=SimpleNamespace(can_open_chat=True), tenant_id=world.tenants[0].id, web_user=world.users[0]
        )
    )
    with actor(world, 0):
        first = await task_service.create(CreateTask(title="First", visibility="workspace"))
        second = await task_service.create(CreateTask(title="Second", visibility="workspace"))
        sid = (await task_chat_service.ensure_task_conversation(first.id)).session_id
        await task_chat_service.ensure_task_conversation(second.id)
        assert [t["task_id"] for t in await task_chat_service.list_task_conversations(before=second.id)] == [first.id]
        for i in range(42):
            await agent_messages.append(session_id=sid, role="user", content=str(i))
        cursor = _older(request, sid, await _transcript(sid))
        await agent_messages.append(session_id=sid, role="user", content="later")
        page = await older_chat(request, f"task:{first.id}", "messages", **cursor)
        assert [m["content"] for m in json.loads(page.body)["messages"]] == ["0", "1"]
        with pytest.raises(HTTPException) as denied:
            await older_chat(request, f"task:{second.id}", "messages", **cursor)
        assert denied.value.status_code == 403
        request.state.tenant_id += 1
        with pytest.raises(HTTPException):
            await older_chat(request, f"task:{first.id}", "messages", **cursor)


async def test_saved_page_survives_closed_anchor_and_unreadable_title(task_world, monkeypatch):  # noqa: F811
    import json

    from fastapi import HTTPException

    from app.web.chat import _page_token, _tabs, older_chat

    require_isolated_schema()
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", key)
    world = task_world
    request = SimpleNamespace(
        state=SimpleNamespace(
            web_perms=SimpleNamespace(can_open_chat=True), tenant_id=world.tenants[0].id, web_user=world.users[0]
        )
    )
    with actor(world, 0):
        tasks = []
        for i in range(22):
            # One task will fail the service's per-row decryption check on read.
            monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode() if i == 10 else key)
            task = await task_service.create(CreateTask(title=f"Saved {i}", visibility="workspace"))
            await task_chat_service.ensure_task_conversation(task.id)
            tasks.append(task)
        anchor = tasks[2]
        token = _page_token(request, "tasks", anchor.id)
        first = await _tabs(request)
        await task_service.complete(anchor.id, anchor.version)
        response = await older_chat(request, "main", "tasks", anchor.id, token)
        assert [tab["task_id"] for tab in json.loads(response.body)["conversation_tabs"]] == [tasks[1].id, tasks[0].id]
        assert len(first["conversation_tabs"]) == 19
        assert first["saved_cursor"] == {"anchor": anchor.id, "token": token}
        with pytest.raises(HTTPException) as denied:
            await older_chat(request, "main", "tasks", tasks[1].id, token)
        assert denied.value.status_code == 403
