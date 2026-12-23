"""The rendered task editor saves and publishes through the canonical path."""

import re
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from starlette.middleware.sessions import SessionMiddleware

from app.core.config import settings
from app.core.database import async_session_maker
from app.models.planner import Task, TaskRun, TaskTrigger
from app.models.planner.execution_plan import TaskPlanRevision
from app.services.planner.canonical_tasks import task_service
from app.web.task_surface import router

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def editor_client():
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="local-test-session")
    app.mount("/static", StaticFiles(directory="app/static"), name="static")
    app.include_router(router, prefix="/web")
    app.state.csrf_manager = SimpleNamespace(
        generate_token=lambda: "test-form-token", verify_token=lambda value: value == "test-form-token"
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://editor.test") as client:
        yield client


async def _state(task_id):
    async with async_session_maker() as session:
        counts = [
            await session.scalar(select(func.count()).select_from(model).where(model.task_id == task_id))
            for model in (TaskPlanRevision, TaskRun)
        ]
        trigger = await session.scalar(select(TaskTrigger).where(TaskTrigger.task_id == task_id))
        return *counts, trigger


def _preview_form(source_id, **values):
    return {
        "_csrf": "test-form-token",
        "intent": "preview",
        "task_type": "social",
        "platform": "vk",
        "source_ids": str(source_id),
        "queries": "example\nsecond",
        "queries_match": "all",
        "schedule_type": "weekdays",
        "schedule_time": "09:15",
        "schedule_timezone": "Europe/Moscow",
        "digest": "no",
        **values,
    }


def _allow_phrase_search(monkeypatch):
    """Add only the search method missing from the synthetic wall-only connection."""
    grants = settings.VK_SERVICE_METHOD_GRANTS
    assert "newsfeed.search" not in grants
    monkeypatch.setattr(settings, "VK_SERVICE_METHOD_GRANTS", [*grants, "newsfeed.search"])
    monkeypatch.setattr(
        settings, "VK_SERVICE_METHOD_SCOPES", {**settings.VK_SERVICE_METHOD_SCOPES, "newsfeed.search": []}
    )


async def test_editor_publishes_on_same_task_only_after_confirmation(workspace, vk_sources, editor_client, monkeypatch):
    own, foreign = vk_sources
    with workspace.scope():
        entry = await editor_client.get("/web/tasks/new")
        assert entry.status_code == 200 and 'name="title"' in entry.text
        assert f'name="source_ids" value="{own}"' in entry.text
        assert f'name="source_ids" value="{foreign}"' not in entry.text
        created = await editor_client.post(
            "/web/tasks/new", data={"_csrf": "test-form-token", "title": "Synthetic monitoring"}
        )
        assert created.status_code == 303
        target = created.headers["location"].split("?", 1)[0]
        task_id = int(target.rsplit("/", 1)[1])
        assert await _state(task_id) == (0, 0, None)

        editor = f"{target}/automation"
        invalid = await editor_client.post(editor, data=_preview_form(foreign, expected_version="1"))
        assert invalid.status_code == 422 and "Выбранный источник недоступен" in invalid.text
        denied = await editor_client.post(editor, data=_preview_form(own, expected_version="1"))
        assert denied.status_code == 422 and "Выбранный источник недоступен" in denied.text
        assert 'name="confirmation"' not in denied.text
        assert await _state(task_id) == (0, 0, None)

        wall_only = settings.VK_SERVICE_METHOD_GRANTS
        _allow_phrase_search(monkeypatch)
        foreign_retry = await editor_client.post(editor, data=_preview_form(foreign, expected_version="1"))
        assert foreign_retry.status_code == 422 and "Выбранный источник недоступен" in foreign_retry.text
        info = await editor_client.post(editor, data=_preview_form(own, expected_version="1"))
        assert info.status_code == 200 and 'name="confirmation"' in info.text
        confirmation = re.search(r'name="confirmation" value="([^"]+)"', info.text).group(1)
        assert await _state(task_id) == (0, 0, None)

        data = _preview_form(own, expected_version="1", intent="publish", confirmation=confirmation)
        with monkeypatch.context() as revoked:
            revoked.setattr(settings, "VK_SERVICE_METHOD_GRANTS", wall_only)
            refused = await editor_client.post(editor, data=data)
            assert refused.status_code == 422 and "Выбранный источник недоступен" in refused.text
            assert await _state(task_id) == (0, 0, None)
        changed = await editor_client.post(editor, data={**data, "schedule_time": "12:00"})
        assert changed.status_code == 422
        assert await _state(task_id) == (0, 0, None)

        published = await editor_client.post(editor, data=data)
        assert published.status_code == 303 and published.headers["location"].split("?", 1)[0] == target
        revisions, runs, trigger = await _state(task_id)
        assert (revisions, runs, trigger.enabled, trigger.cron_expression) == (1, 0, True, "15 9 * * 1-5")
        assert (await editor_client.post(editor, data=data)).status_code == 409
        reopened = await editor_client.get(editor)
        assert reopened.status_code == 200 and "example\nsecond" in reopened.text
        detail = await editor_client.get(target)
        assert detail.status_code == 200 and "Выполнить сейчас" in detail.text
        run = await editor_client.post(
            f"{target}/run",
            data={"_csrf": "test-form-token", "expected_revision": "1", "request_key": "editor-manual"},
        )
        assert run.status_code == 303
        revisions, runs, after = await _state(task_id)
        assert (revisions, runs, after.next_due_at) == (1, 1, trigger.next_due_at)
        assert (await task_service.get(task_id)).status == "in_progress"


async def test_create_preview_rolls_back_invalid_task_and_keeps_draft(
    workspace, vk_sources, editor_client, monkeypatch
):
    _allow_phrase_search(monkeypatch)
    own, foreign = vk_sources
    with workspace.scope():
        title = "Synthetic draft"
        refused = await editor_client.post("/web/tasks/new", data=_preview_form(foreign, title=title))
        assert refused.status_code == 422 and f'value="{title}"' in refused.text
        async with async_session_maker() as session:
            assert not await session.scalar(select(Task.id).where(Task.tenant_id == workspace.tenants[0].id))
        saved = await editor_client.post("/web/tasks/new", data=_preview_form(own, title=title))
        assert saved.status_code == 200
        async with async_session_maker() as session:
            task_id = await session.scalar(select(Task.id).where(Task.tenant_id == workspace.tenants[0].id))
        assert task_id is not None
        assert f'action="/web/tasks/{task_id}/compose"' in saved.text
        assert await _state(task_id) == (0, 0, None)


async def test_editor_back_keyboard_and_layout(workspace, vk_sources, editor_client):
    playwright = pytest.importorskip("playwright.async_api")

    async def render(route):
        request = route.request
        if not request.url.startswith("http://editor.test/"):
            await route.abort()
            return
        response = await editor_client.request(request.method, request.url, content=request.post_data_buffer)
        await route.fulfill(status=response.status_code, body=response.content, headers=dict(response.headers))

    with workspace.scope():
        async with playwright.async_playwright() as runtime:
            browser = await runtime.chromium.launch(channel="chromium")
            for width, theme in [(1360, "light"), (1360, "dark"), (390, "light"), (390, "dark")]:
                page = await browser.new_page(viewport={"width": width, "height": 780}, color_scheme=theme)
                await page.route("**/*", render)
                await page.goto("http://editor.test/web/tasks/new")
                panel = page.locator("[data-task-create]")
                box = await panel.bounding_box()
                assert box["x"] >= 0 and box["x"] + box["width"] <= width + 1
                assert await page.locator("html").evaluate("(el) => el.classList.contains('dark')") == (theme == "dark")
                await page.locator("#create-title").fill("Synthetic browser task")
                await page.get_by_role("button", name="Мастер настройки").press("Enter")
                await page.get_by_role("radio", name="Мониторинг соцсетей").check()
                await page.get_by_role("button", name="Далее").press("Enter")
                await page.get_by_role("checkbox", name="ВКонтакте").check()
                await page.get_by_role("button", name="Далее").press("Enter")
                await page.get_by_role("checkbox", name="Synthetic VK source").check()
                await page.locator("#task-queries").fill("news\nreleases")
                await page.get_by_role("button", name="Далее").press("Enter")
                await page.locator('input[name="start_date"]').fill("2026-04-01")
                await page.get_by_role("button", name="Далее").press("Enter")
                for _ in range(2):
                    await page.get_by_role("button", name="Назад").press("Enter")
                assert await page.get_by_role("checkbox", name="Synthetic VK source").is_checked()
                assert await page.locator("#task-queries").input_value() == "news\nreleases"
                for _ in range(2):
                    await page.get_by_role("button", name="Назад").press("Enter")
                await page.get_by_role("radio", name="Выполнить вручную").check()
                await page.get_by_role("radio", name="Мониторинг соцсетей").check()
                await page.get_by_role("button", name="Далее").press("Enter")
                await page.get_by_role("button", name="Далее").press("Enter")
                assert not await page.get_by_role("checkbox", name="Synthetic VK source").is_checked()
                assert await page.locator("#create-title").input_value() == "Synthetic browser task"
                print(f"{width}px {theme}: editor x={box['x']:.0f}, width={box['width']:.0f}")
                await page.close()
            await browser.close()


async def test_editor_publishes_an_optional_scenario_but_refuses_a_paused_subscription(
    workspace, vk_sources, editor_client, monkeypatch
):
    from datetime import datetime, timezone
    from decimal import Decimal

    from sqlalchemy import delete

    from app.models import DigestSubscription, PersonalBillingAccount
    from app.services.task_execution_plans import execution_plan_service

    _allow_phrase_search(monkeypatch)
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    account = PersonalBillingAccount(
        user_id=workspace.user.id,
        is_active=True,
        daily_limit_usd=Decimal("1"),
        configured_at=datetime.now(timezone.utc),
        policy_version="personal-daily-cap-v1",
    )
    async with async_session_maker() as session, session.begin():
        session.add(account)
    try:
        own, _ = vk_sources
        with workspace.scope():
            data = _preview_form(own, title="Synthetic digest")
            created = await editor_client.post(
                "/web/tasks/new",
                data={
                    **data,
                    "intent": "scenario",
                    "scenario_name": "Transit summary",
                    "scenario_prompt": "Summarize changes in routes.",
                },
            )
            assert created.status_code == 200
            scenario_id = re.search(
                r'name="scenario_id" value="(\d+)".*?data-popover-option="\1" aria-selected="true"><span data-popover-option-label>Transit summary</span>',
                created.text,
                re.S,
            ).group(1)
            preview_data = {
                **data,
                "scenario_id": scenario_id,
                "digest_period": "week",
                "pay_with_own_account": "yes",
            }
            preview = await editor_client.post("/web/tasks/new", data=preview_data)
            # CR removed the subscription control. A stale form cannot arm one either.
            assert preview.status_code == 200 and 'name="digest_period"' not in preview.text
            editor = re.search(
                r'<form method="post" action="(/web/tasks/\d+/(?:automation|compose))"', preview.text
            ).group(1)
            token = re.search(r'name="confirmation" value="([^"]+)"', preview.text).group(1)
            blocked = await editor_client.post(
                editor,
                data={**preview_data, "intent": "publish", "expected_version": "1", "confirmation": token},
            )
            assert blocked.status_code == 403
            original_id = int(editor.split("/")[-2])
            assert await _state(original_id) == (0, 0, None)
            async with async_session_maker() as session:
                assert await session.scalar(select(DigestSubscription.id).filter_by(task_id=original_id)) is None

            # Preview again on the same card, with only the supported scenario settings.
            preview_data.pop("digest_period")
            editor = f"/web/tasks/{original_id}/automation"
            preview = await editor_client.post(editor, data={**preview_data, "expected_version": "1"})
            assert preview.status_code == 200 and 'name="confirmation"' in preview.text
            token = re.search(r'name="confirmation" value="([^"]+)"', preview.text).group(1)
            saved = await editor_client.post(
                editor,
                data={**preview_data, "intent": "publish", "expected_version": "1", "confirmation": token},
            )
            assert saved.status_code == 303
            task_id = int(saved.headers["location"].split("?", 1)[0].rsplit("/", 1)[1])
            assert task_id == original_id
            async with async_session_maker() as session:
                assert await session.scalar(select(DigestSubscription.id).filter_by(task_id=task_id)) is None
            admitted = await execution_plan_service.load_for_admission(task_id, 1)
            assert [step.operation for step in admitted.plan.steps] == [
                "social.collect",
                "social.analyze",
            ]
            assert "Summarize changes in routes." in admitted.methodology_json
            assert (await _state(task_id))[1] == 0
    finally:
        async with async_session_maker() as session, session.begin():
            await session.execute(
                delete(PersonalBillingAccount).where(PersonalBillingAccount.user_id == workspace.user.id)
            )


async def test_published_phrases_filter_existing_post_references(workspace, vk_sources, monkeypatch):
    from app.api.v2 import tasks as api
    from app.jobs.dispatcher import _execute_claimed
    from app.models import CollectedItem
    from app.models.managers.job_manager import JobManager
    from app.schemas.work_tasks import PlanPublication, WorkTaskCreate
    from app.services.task_parameters import parse_collection_parameters

    _allow_phrase_search(monkeypatch)
    source_id, _ = vk_sources
    async with async_session_maker() as session, session.begin():
        expected = CollectedItem(
            tenant_id=workspace.tenants[0].id, source_id=source_id, content_hash="match", text="A transit update"
        )
        session.add_all(
            [
                expected,
                CollectedItem(
                    tenant_id=workspace.tenants[0].id, source_id=source_id, content_hash="other", text="Transit only"
                ),
            ]
        )
    plan = {
        "bindings": [
            {"name": "vk", "capability": "vk.posts.read", "resource_id": source_id, "vk_access": {"mode": "api"}}
        ],
        "steps": [
            {
                "name": "cached",
                "operation": "social.cached",
                "bindings": ["vk"],
                "parameters": {
                    "collection": parse_collection_parameters(
                        {"queries": ["transit", "update"], "queries_match": "all"}
                    )
                },
            }
        ],
    }
    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="Search the cached posts"))
        await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        receipt = await api.run_task(task.id, "editor-test-query")
    job = await JobManager.claim_job(receipt.job_id)
    assert (await _execute_claimed(job))["status"] == "done"
    with workspace.scope():
        result = await api.run_results(receipt.run_id)
        assert result["items"] == [{"kind": "collected", "id": expected.id, "source_id": source_id}]


def _browser_form(html: str) -> dict[str, list[str]]:
    """Rebuild the submission a browser would send for the wizard form."""
    from bs4 import BeautifulSoup

    form = BeautifulSoup(html, "html.parser").select_one("form[data-task-editor]")
    assert form is not None
    data: dict[str, list[str]] = {}
    for element in form.select("input[name], select[name], textarea[name]"):
        name = element.get("name")
        if not name or element.has_attr("disabled"):
            continue
        if element.name == "input":
            kind = (element.get("type") or "text").lower()
            if kind in {"checkbox", "radio"}:
                if not element.has_attr("checked"):
                    continue
                value = element.get("value", "on")
            elif kind in {"submit", "button", "file"}:
                continue
            else:
                value = element.get("value", "")
        elif element.name == "select":
            option = element.select_one("option[selected]") or element.select_one("option")
            value = option.get("value", "") if option else ""
        else:
            value = element.get_text()
        data.setdefault(name, []).append(value)
    return data


async def test_review_step_republishes_the_previewed_plan(workspace, vk_sources, editor_client):
    """The review form must round-trip every field: a lost source type invalidates the token."""
    own, _ = vk_sources
    with workspace.scope():
        created = await editor_client.post("/web/tasks/new", data={"_csrf": "test-form-token", "title": "Synthetic"})
        assert created.status_code == 303
        target = created.headers["location"].split("?", 1)[0]
        editor = f"{target}/automation"
        preview_data = {name: [value] for name, value in _preview_form(own, expected_version="1").items()}
        # A saved multi-type draft includes discovery. Service access alone must refuse it.
        preview_data["source_types"] = ["group", "public", "page", "search", "user"]
        preview_data["window_type"] = ["since"]
        preview_data["start_date"] = ["2026-04-01"]
        denied = await editor_client.post(editor, data=preview_data)
        assert denied.status_code == 422 and "Для поиска людей и сообществ нужен личный аккаунт VK." in denied.text
        assert await _state(int(target.rsplit("/", 1)[1])) == (0, 0, None)

        from app.models.identity.user_credential import UserCredential
        from app.utils.crypto import encrypt_secret

        methods = [*settings.VK_SERVICE_METHOD_GRANTS, "newsfeed.search", "users.search", "groups.search"]
        async with async_session_maker() as db, db.begin():
            db.add(
                UserCredential(
                    user_id=workspace.user.id,
                    platform="vk",
                    kind="user_token",
                    secret_encrypted=encrypt_secret("synthetic-discovery"),
                    meta={"vk_method_grants": methods, "vk_method_scopes": {name: [] for name in methods}},
                )
            )
        preview = await editor_client.post(editor, data=preview_data)
        assert preview.status_code == 200 and 'name="confirmation"' in preview.text
        publish_data = _browser_form(preview.text)
        publish_data["intent"] = "publish"
        publish = await editor_client.post(editor, data=publish_data)
        assert "Параметры изменились или подтверждение устарело" not in publish.text
        assert publish.status_code == 303
