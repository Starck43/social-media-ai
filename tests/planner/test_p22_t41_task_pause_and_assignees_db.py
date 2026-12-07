"""Real PostgreSQL tests for P22-T41: pause comment/actor persistence, schedule pause, owner assignee default, co-assignees, atomic edit/create, plan projection and the tomorrow deadline."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, update
from starlette.middleware.sessions import SessionMiddleware

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import PersonalBillingAccount, PlatformRole, Source, Task, TenantUser, User, WorkspaceRole
from app.models.planner import TaskParticipant, TaskTrigger
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.tasks import PlannerConflict
from app.services.workspace import task_hub
from app.types import ActionType
from app.web.task_surface import router

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
MOSCOW = ZoneInfo("Europe/Moscow")
COARSE_SOCIAL_PLAN = {"task_type": "social", "platform": "vk", "platforms": ["vk"], "plan_readonly": "yes"}


@pytest_asyncio.fixture
async def p22_t41_client():
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="local-test-session")
    app.mount("/static", StaticFiles(directory="app/static"), name="static")
    app.include_router(router, prefix="/web")
    app.state.csrf_manager = SimpleNamespace(
        generate_token=lambda: "test-form-token", verify_token=lambda value: value == "test-form-token"
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://editor.test") as client:
        yield client


def _social_form(source_id: int, *, title: str, visibility: str = "private") -> dict:
    return {
        "_csrf": "test-form-token",
        "intent": "preview",
        "task_type": "social",
        "platform": "vk",
        "source_ids": str(source_id),
        "queries": "brand",
        "queries_match": "any",
        "schedule_type": "weekdays",
        "schedule_time": "09:15",
        "schedule_timezone": "Europe/Moscow",
        "digest": "no",
        "visibility": visibility,
        "title": title,
    }


async def _publish_social_task(
    client, source_id: int, *, title: str, visibility: str = "private", scenario: bool = False
) -> int:
    """Create a task with a published social plan through the real editor flow."""
    form = _social_form(source_id, title=title, visibility=visibility)
    if scenario:
        created = await client.post(
            "/web/tasks/new",
            data={
                "_csrf": "test-form-token",
                "intent": "scenario",
                "scenario_name": f"{title} scenario",
                "scenario_prompt": "Summarize posts.",
            },
        )
        assert created.status_code == 200
        scenario_id = re.search(
            r'name="scenario_id" value="(\d+)".*?data-popover-option="\1" aria-selected="true"><span data-popover-option-label>'
            + re.escape(f"{title} scenario")
            + r"</span>",
            created.text,
            re.S,
        ).group(1)
        form.update(scenario_id=scenario_id, pay_with_own_account="yes")
    preview = await client.post("/web/tasks/new", data=form)
    assert preview.status_code == 200
    editor_action = re.search(
        r'<form method="post" action="(/web/tasks/\d+/(?:automation|compose))"', preview.text
    ).group(1)
    token = re.search(r'name="confirmation" value="([^"]+)"', preview.text).group(1)
    published = await client.post(
        editor_action,
        data={**form, "intent": "publish", "expected_version": "1", "confirmation": token},
    )
    assert published.status_code == 303
    return int(published.headers["location"].split("?", 1)[0].rsplit("/", 1)[1])


async def _billing_account(user_id: int) -> None:
    async with async_session_maker() as session, session.begin():
        session.add(
            PersonalBillingAccount(
                user_id=user_id,
                is_active=True,
                daily_limit_usd=Decimal("1"),
                configured_at=datetime.now(timezone.utc),
                policy_version="personal-daily-cap-v1",
            )
        )


async def _drop_billing_account(user_id: int) -> None:
    async with async_session_maker() as session, session.begin():
        await session.execute(delete(PersonalBillingAccount).where(PersonalBillingAccount.user_id == user_id))


async def test_pause_comment_disables_schedule_and_resumes_on_start(workspace, vk_sources, p22_t41_client, monkeypatch):
    own, _ = vk_sources
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    await _billing_account(workspace.user.id)
    try:
        with workspace.scope():
            task_id = await _publish_social_task(p22_t41_client, own, title="Paused Scenario Task", scenario=True)

            current = await task_service.get(task_id)
            # Empty pause comment fails closed
            with pytest.raises(ValueError, match="invalid_pause_comment"):
                await task_hub.pause_task(task_id, expected_version=current.version, comment="   ")

            # Stale version fails closed
            with pytest.raises(PlannerConflict):
                await task_hub.pause_task(task_id, expected_version=current.version - 1, comment="Stale")

            # Valid pause saves comment, actor, timestamp, and disables active trigger
            response = await p22_t41_client.post(
                f"/web/tasks/{task_id}/pause",
                data={
                    "_csrf": "test-form-token",
                    "expected_version": str(current.version),
                    "comment": "Ожидаем данные клиента",
                    "pause_schedule": "yes",
                },
            )
            assert response.status_code == 303
            paused = await task_service.get(task_id)
            assert paused.paused_by_user_id == workspace.user.id
            assert paused.pause_comment == "Ожидаем данные клиента"
            assert paused.paused_at is not None

            async with async_session_maker() as session:
                trigger = await session.scalar(select(TaskTrigger).where(TaskTrigger.task_id == task_id))
                assert trigger is not None and trigger.enabled is False and trigger.next_due_at is None
                db_row = await session.scalar(select(Task).where(Task.id == task_id))
                assert db_row.paused_by_user_id == workspace.user.id
                assert db_row.pause_comment_encrypted == "Ожидаем данные клиента"

            card = await task_hub.card(task_id)
            assert card["task"]["paused_by_username"] == workspace.user.username
            assert card["task"]["pause_comment"] == "Ожидаем данные клиента"

            # Taking task into work clears pause metadata
            response = await p22_t41_client.post(
                f"/web/tasks/{task_id}/quick-action",
                data={
                    "_csrf": "test-form-token",
                    "operation": "resume",
                    "expected_version": str(paused.version),
                    "return_to": f"/web/tasks/{task_id}?tab=manage",
                },
            )
            assert response.status_code == 303
            resumed = await task_service.get(task_id)
            assert resumed.status == "in_progress"
            assert resumed.paused_at is None
            assert resumed.paused_by_user_id is None
            assert resumed.pause_comment == ""
    finally:
        await _drop_billing_account(workspace.user.id)


async def test_workspace_owner_default_assignee_and_co_assignees(workspace, p22_t41_client):
    async with async_session_maker() as session, session.begin():
        analyst_role_id = await session.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "analyst"))
        user_role_id = await session.scalar(select(PlatformRole.id).where(PlatformRole.codename == "user"))
        co1 = User(
            username=f"p22_t41_co1_{workspace.tenants[0].id}",
            email=f"p22_t41_co1_{workspace.tenants[0].id}@example.test",
            hashed_password="synthetic",
            role_id=user_role_id,
            is_active=True,
        )
        co2 = User(
            username=f"p22_t41_co2_{workspace.tenants[0].id}",
            email=f"p22_t41_co2_{workspace.tenants[0].id}@example.test",
            hashed_password="synthetic",
            role_id=user_role_id,
            is_active=True,
        )
        session.add_all([co1, co2])
        await session.flush()
        session.add_all(
            [
                TenantUser(
                    tenant_id=workspace.tenants[0].id,
                    user_id=co1.id,
                    channel="web",
                    external_user_id=str(co1.id),
                    role_id=analyst_role_id,
                    is_active=True,
                ),
                TenantUser(
                    tenant_id=workspace.tenants[0].id,
                    user_id=co2.id,
                    channel="web",
                    external_user_id=str(co2.id),
                    role_id=analyst_role_id,
                    is_active=True,
                ),
            ]
        )
        co1_id, co2_id = co1.id, co2.id

    try:
        with workspace.scope():
            # Workspace owner resolved for assignee default
            assert await task_hub.workspace_owner_id() == workspace.user.id

            # Private visibility with co-assignees fails closed
            refused = await p22_t41_client.post(
                "/web/tasks/new",
                data={
                    "_csrf": "test-form-token",
                    "title": "Private task",
                    "visibility": "private",
                    "collaborator_ids": str(co1_id),
                },
            )
            assert refused.status_code == 422

            # Shared visibility defaults assignee to owner and saves multiple co-assignees
            created = await p22_t41_client.post(
                "/web/tasks/new",
                data={
                    "_csrf": "test-form-token",
                    "title": "Team task with co-assignees",
                    "visibility": "shared",
                    "collaborator_ids": [str(co1_id), str(co2_id)],
                },
                follow_redirects=False,
            )
            assert created.status_code == 303
            task_id = int(created.headers["location"].split("?", 1)[0].rsplit("/", 1)[1])

            saved = await task_service.get(task_id)
            assert saved.assignee_id == workspace.user.id
            assert saved.due_at is None and saved.due_date is None

            async with async_session_maker() as session:
                collab_ids = set(
                    await session.scalars(
                        select(TaskParticipant.user_id).where(
                            TaskParticipant.task_id == task_id,
                            TaskParticipant.role == "collaborator",
                        )
                    )
                )
                assert collab_ids == {co1_id, co2_id}

            # Update via /edit keeps co1, removes co2
            edited = await p22_t41_client.post(
                f"/web/tasks/{task_id}/edit",
                data={
                    "_csrf": "test-form-token",
                    "expected_version": str(saved.version),
                    "title": "Team task updated",
                    "visibility": "shared",
                    "assignee_id": str(workspace.user.id),
                    "collaborators_present": "1",
                    "collaborator_ids": str(co1_id),
                },
                follow_redirects=False,
            )
            assert edited.status_code == 303
            async with async_session_maker() as session:
                collab_ids = set(
                    await session.scalars(
                        select(TaskParticipant.user_id).where(
                            TaskParticipant.task_id == task_id,
                            TaskParticipant.role == "collaborator",
                        )
                    )
                )
                assert collab_ids == {co1_id}
    finally:
        async with async_session_maker() as session, session.begin():
            await session.execute(delete(User).where(User.id.in_((co1_id, co2_id))))


async def test_failed_collaborator_edit_rolls_back_basic_fields(workspace, p22_t41_client):
    """A rejected membership edit must not commit the title or task version first."""
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Before rejected edit", visibility="shared"))
        response = await p22_t41_client.post(
            f"/web/tasks/{task.id}/edit",
            data={
                "_csrf": "test-form-token",
                "expected_version": str(task.version),
                "title": "Must roll back",
                "visibility": "shared",
                "collaborators_present": "1",
                "collaborator_ids": "2147483647",
            },
        )
        assert response.status_code == 422
        assert "соисполнитель" in response.text.lower()
        saved = await task_service.get(task.id)
        assert saved.title == task.title
        assert saved.version == task.version


async def test_failed_collaborator_create_leaves_no_orphan_task(workspace, p22_t41_client):
    """Task creation and participant validation form one operation."""
    title = "P22-T41 rejected collaborator creation"
    with workspace.scope():
        response = await p22_t41_client.post(
            "/web/tasks/new",
            data={
                "_csrf": "test-form-token",
                "title": title,
                "visibility": "shared",
                "collaborator_ids": "2147483647",
            },
        )
        assert response.status_code == 422
        async with async_session_maker() as session:
            rows = list(await session.scalars(select(Task).where(Task.tenant_id == workspace.tenants[0].id)))
        assert title not in [task_service.project(row).title for row in rows]


@pytest.mark.parametrize(
    "payload",
    [
        {"collaborator_ids": "garbage"},
        {"collaborator_ids": "0"},
        {"collaborator_ids": ""},
        {"due_date": "2026-13-40", "due_time": "10:00"},
    ],
)
async def test_edit_rejects_malformed_input_without_partial_write(workspace, p22_t41_client, payload):
    """Malformed collaborators or an impossible date refuse the whole edit, title included."""
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Before malformed edit", visibility="shared"))
        response = await p22_t41_client.post(
            f"/web/tasks/{task.id}/edit",
            data={
                "_csrf": "test-form-token",
                "expected_version": str(task.version),
                "title": "Must roll back",
                "visibility": "shared",
                **payload,
            },
        )
        assert response.status_code == 422
        saved = await task_service.get(task.id)
        assert saved.title == task.title
        assert saved.version == task.version


async def test_rejected_inline_plan_edit_rolls_back_basic_fields(workspace, vk_sources, p22_t41_client):
    """An inline plan that cannot be resolved refuses the edit; the title change is not kept."""
    own, _ = vk_sources
    with workspace.scope():
        task_id = await _publish_social_task(p22_t41_client, own, title="Before rejected inline plan")
        before = await task_service.get(task_id)
        response = await p22_t41_client.post(
            f"/web/tasks/{task_id}/edit",
            data={
                "_csrf": "test-form-token",
                "expected_version": str(before.version),
                "title": "Must roll back",
                "has_inline_plan": "1",
                "task_type": "social",
                "platform": "vk",
                "source_ids": "2147483647",
                "queries": "brand",
                "queries_match": "any",
                "schedule_type": "weekdays",
                "schedule_time": "09:15",
                "schedule_timezone": "Europe/Moscow",
                "digest": "no",
            },
        )
        assert response.status_code == 422
        saved = await task_service.get(task_id)
        assert saved.title == "Before rejected inline plan"
        assert saved.version == before.version


async def test_card_projects_plan_detail_only_for_source_viewing_editors(
    workspace, vk_sources, p22_t41_client, monkeypatch
):
    """Plan values, source names and the scenario follow the viewer's rights, not just task visibility."""
    own, _ = vk_sources
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    await _billing_account(workspace.user.id)
    try:
        with workspace.scope():
            task_id = await _publish_social_task(
                p22_t41_client, own, title="Projection Task", visibility="workspace", scenario=True
            )
            owner_card = await task_hub.card(task_id)
            assert owner_card["task"]["plan_values"]["source_ids"] == [own]
            assert owner_card["task"]["plan_values"]["scenario_id"]
            assert "plan_readonly" not in owner_card["task"]["plan_values"]
            assert owner_card["task"]["source_names"] == ["Synthetic VK source"]
            assert owner_card["task"]["scenario_name"] == "Projection Task scenario"

        # Source access alone must not disclose a scenario reference through inline plan values.
        with (
            tenant_scope(workspace.tenants[0].id),
            permission_scope(
                workspace.user,
                member_grants=workspace_grants("owner") - {("agentscenario", ActionType.VIEW)},
            ),
        ):
            restricted_card = await task_hub.card(task_id)
            assert restricted_card["task"]["plan_values"] == COARSE_SOCIAL_PLAN
            assert restricted_card["task"]["source_names"] == []
            assert restricted_card["task"]["scenario_name"] == ""

        # A workspace viewer may open the task but learns only the coarse automation kind.
        with (
            tenant_scope(workspace.tenants[0].id),
            permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")),
        ):
            viewer_card = await task_hub.card(task_id)
            assert viewer_card["task"]["has_scenario"] is True
            assert viewer_card["task"]["plan_values"] == COARSE_SOCIAL_PLAN
            assert viewer_card["task"]["source_names"] == []
            assert viewer_card["task"]["scenario_name"] == ""
            assert not any(action["reference"] == "edit" for action in viewer_card["actions"]["actions"])

        # Even the owner gets the coarse projection once a bound source is invisible to them.
        async with async_session_maker() as session, session.begin():
            await session.execute(update(Source).where(Source.id == own).values(owner_user_id=workspace.other_user.id))
        try:
            with workspace.scope():
                hidden_card = await task_hub.card(task_id)
                assert hidden_card["task"]["plan_values"] == COARSE_SOCIAL_PLAN
                assert hidden_card["task"]["source_names"] == []
                assert hidden_card["task"]["scenario_name"] == "Projection Task scenario"
        finally:
            async with async_session_maker() as session, session.begin():
                await session.execute(update(Source).where(Source.id == own).values(owner_user_id=None))
    finally:
        await _drop_billing_account(workspace.user.id)


async def test_postpone_moves_every_deadline_to_tomorrow_in_task_timezone(workspace):
    """«Move to tomorrow» is the day after now in the task zone, never deadline + 1 day."""
    now = datetime(2026, 12, 3, 22, 30, tzinfo=timezone.utc)  # already 2026-12-04 01:30 in Moscow
    with workspace.scope():
        overdue = await task_service.create(
            CreateTask(
                title="Overdue timed", timezone="Europe/Moscow", due_at=datetime(2026, 11, 1, 18, 0, tzinfo=MOSCOW)
            )
        )
        future = await task_service.create(
            CreateTask(
                title="Future timed", timezone="Europe/Moscow", due_at=datetime(2027, 1, 10, 9, 0, tzinfo=MOSCOW)
            )
        )
        all_day = await task_service.create(
            CreateTask(title="All-day", timezone="Europe/Moscow", due_date=date(2026, 11, 20))
        )
        undated = await task_service.create(CreateTask(title="Undated", timezone="Europe/Moscow"))
        for task, expected_at, expected_day in (
            (overdue, datetime(2026, 12, 5, 18, 0, tzinfo=MOSCOW), None),
            (future, datetime(2026, 12, 5, 9, 0, tzinfo=MOSCOW), None),
            (all_day, None, date(2026, 12, 5)),
            (undated, None, date(2026, 12, 5)),
        ):
            notice = await task_hub.quick_action(task.id, operation="postpone", now=now)
            assert notice == "✓ Срок задачи перенесён на завтра"
            moved = await task_service.get(task.id)
            assert moved.due_at == expected_at
            assert moved.due_date == expected_day
            assert moved.version == task.version + 1


async def test_quick_pills_persist_and_reject_stale_versions(workspace, p22_t41_client):
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Editable pills"))
        version = task.version
        for field, value in (("priority", "high"), ("visibility", "shared")):
            response = await p22_t41_client.post(
                f"/web/tasks/{task.id}/field",
                data={"_csrf": "test-form-token", "expected_version": str(version), "field": field, "value": value},
            )
            assert response.status_code == 200
            version = response.json()["version"]
            saved = await task_service.get(task.id)
            assert getattr(saved, field) == value
            assert saved.version == version
        denied_status = await p22_t41_client.post(
            f"/web/tasks/{task.id}/field",
            data={
                "_csrf": "test-form-token",
                "expected_version": str(version),
                "field": "status",
                "value": "in_progress",
            },
        )
        assert denied_status.status_code == 422
        assert (await task_service.get(task.id)).status == "todo"
        stale = await p22_t41_client.post(
            f"/web/tasks/{task.id}/field",
            data={
                "_csrf": "test-form-token",
                "expected_version": str(task.version),
                "field": "priority",
                "value": "low",
            },
        )
        assert stale.status_code == 409
        saved = await task_service.get(task.id)
        assert saved.priority == "high" and saved.version == version


async def test_accepted_inline_plan_save_preserves_pause_and_manual_resume(
    workspace, vk_sources, p22_t41_client, monkeypatch
):
    own, _ = vk_sources
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    await _billing_account(workspace.user.id)
    try:
        with workspace.scope():
            task_id = await _publish_social_task(p22_t41_client, own, title="Paused inline save", scenario=True)
            current = await task_service.get(task_id)
            paused = await task_hub.pause_task(task_id, expected_version=current.version, comment="Waiting")
            card = await task_hub.card(task_id)
            values = card["task"]["plan_values"]
            edited = await p22_t41_client.post(
                f"/web/tasks/{task_id}/edit",
                data={
                    **_social_form(own, title="Edited while paused"),
                    "has_inline_plan": "1",
                    "expected_version": str(paused.version),
                    "scenario_id": str(values["scenario_id"]),
                    "pay_with_own_account": "yes",
                    "queries": "changed search",
                },
            )
            assert edited.status_code == 303
            saved = await task_service.get(task_id)
            assert saved.title == "Edited while paused"
            assert saved.paused_at == paused.paused_at and saved.pause_comment == "Waiting"
            card = await task_hub.card(task_id)
            assert card["task"]["plan_values"]["queries"] == "changed search"
            assert card["task"]["trigger"]["enabled"] is False
            assert card["task"]["trigger"]["next_due_at"] is None
            # Direct schedule configuration cannot bypass the pause either.
            await task_hub.set_schedule(
                task_id, revision=card["task"]["run_revision"], expected_version=saved.version, enabled=True
            )
            assert (await task_hub.card(task_id))["task"]["trigger"]["enabled"] is False
            # P22-T47: resuming revalidates and restores autostart atomically.
            await task_hub.quick_action(task_id, operation="start", expected_version=saved.version)
            resumed = await task_service.get(task_id)
            assert resumed.paused_at is None and resumed.status == "in_progress"
            card = await task_hub.card(task_id)
            assert card["task"]["trigger"]["enabled"] is True
            assert card["task"]["trigger"]["next_due_at"] is not None
    finally:
        await _drop_billing_account(workspace.user.id)


async def test_create_pills_persist_selected_values(workspace, p22_t41_client):
    with workspace.scope():
        response = await p22_t41_client.post(
            "/web/tasks/new",
            data={
                "_csrf": "test-form-token",
                "title": "Selected create pills",
                "status": "in_progress",
                "priority": "high",
                "visibility": "shared",
            },
        )
        assert response.status_code == 303
        task_id = int(response.headers["location"].split("?", 1)[0].rsplit("/", 1)[1])
        saved = await task_service.get(task_id)
        assert (saved.status, saved.priority, saved.visibility) == ("in_progress", "high", "shared")
