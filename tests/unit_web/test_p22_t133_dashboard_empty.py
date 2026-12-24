"""Dashboard GET and real themed browser rendering with synthetic read boundaries."""

import json
import os
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import SQLAlchemyError

from app.core import database
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.services.workspace import task_run_window, today_agenda, today_feed
from app.services.workspace.today import PROVIDER_LIMIT, TodayProjection, TodaySection
from app.types import ActionType
from app.web import dashboard, section_services
from app.web.perms import WebPerms

__source_only__ = True

ROOT = Path(__file__).resolve().parents[2]
MY_WORKSPACE = 11
OTHER_WORKSPACE = 12
RESULT_ID = 33
TASK_ID = 14
WARNING = "ВКонтакте · токен истёк"
PERSONAL_KEY = f"attention:personal_conn:{MY_WORKSPACE}:7:vk:reauth"
ANOTHER_TASK = "Контрольный срок другого пространства"
ANOTHER_RESULT = "Контрольный результат другого пространства"


@pytest.fixture
def site(monkeypatch):
    app = FastAPI()
    app.include_router(dashboard.router, prefix="/web")
    app.mount("/static", StaticFiles(directory=ROOT / "app" / "static"), name="static")
    app.state.csrf_manager = NS(generate_token=lambda: "fixture-csrf")
    user = NS(id=7, is_active=True, username="fixture", role=None, has_admin_access=lambda: False)
    member = NS(
        tenant_id=MY_WORKSPACE, user_id=user.id, channel="web", is_active=True, is_owner=True, role=NS(codename="owner")
    )
    state = NS(
        grants=frozenset(
            (resource, action)
            for resource in ("source", "plannertask")
            for action in (ActionType.VIEW, ActionType.CREATE)
        ),
        source_count=0,
        visible_tasks=False,
        task_reads=[],
        schedule_rows=[],
        personal_feed={"status": "ok", "items": [], "has_older": False, "window_label": "Контрольный период"},
        other_priority={"items": [], "partial": False},
        workspace_connections=[],
        actor_states={},
        status_overrides={},
    )

    @app.middleware("http")
    async def workspace_fixture(request, call_next):
        request.scope["session"] = {
            "app_tenant_id": MY_WORKSPACE,
            "today_item_states": {f"{user.id}:{MY_WORKSPACE}": state.actor_states},
        }
        request.state.web_user = user
        request.state.tenant_id = MY_WORKSPACE
        request.state.tenant = NS(id=MY_WORKSPACE, name="Новый стенд", timezone="UTC")
        request.state.web_perms = WebPerms(user, [member], MY_WORKSPACE, state.grants)
        # Storage and account metadata are synthetic; attention qualification,
        # personal filters, caps and the resulting summaries are production code.
        request.state.today_repository = NS(
            personal_connections_overview=AsyncMock(return_value=[NS(platform="vk", state="reauth", can_connect=True)]),
            workspace_connections=AsyncMock(return_value=state.workspace_connections),
            budget_status=AsyncMock(return_value=None),
            brief=AsyncMock(return_value={"tenant_id": MY_WORKSPACE, "created_at": datetime.now(timezone.utc)}),
        )
        with tenant_scope(MY_WORKSPACE), permission_scope(user, member_grants=state.grants):
            return await call_next(request)

    async def count_sources():
        if isinstance(state.source_count, Exception):
            raise state.source_count
        return state.source_count

    def source_storage(*predicates, **scope):
        assert scope["tenant_id"] == MY_WORKSPACE
        if not predicates:
            return NS(count=count_sources)
        # A scoped lookup for an already configured personal connection finds no binding in this unit fixture.
        return NS(select_related=lambda *_: NS(first=AsyncMock(return_value=None)))

    state.schedules = AsyncMock(side_effect=lambda _stmt: state.schedule_rows)

    @asynccontextmanager
    async def task_storage():
        query = AsyncMock(side_effect=[user.id, MY_WORKSPACE, NS(role_id=2), "owner", state.visible_tasks])
        state.task_reads.append(query)
        yield NS(scalar=query, execute=state.schedules, begin=nullcontext)

    state.source_read = Mock(side_effect=source_storage)
    monkeypatch.setattr(dashboard.Source.objects, "filter", state.source_read)
    monkeypatch.setattr(database, "async_session_maker", task_storage)
    state.service_panel = AsyncMock(return_value={})
    monkeypatch.setattr(section_services, "section_service_context", state.service_panel)

    async def snapshot(self, *, merged_results):
        assert self.workspace_id == MY_WORKSPACE and self.user_id == user.id
        attention = await self.build_attention_section()
        rows = {
            "brief": await self.build_brief_section(context={"attention": attention.items}),
            "today_plan": TodaySection("today_plan", "План", meta={"agenda": {}}),
            "decisions": TodaySection("decisions", "Ждут решения"),
            "awaiting_reply": TodaySection("awaiting_reply", "Ждут ответа"),
            "attention": attention,
        }
        by_key = {key: {**row.to_dict(), **state.status_overrides.get(key, {})} for key, row in rows.items()}
        return {
            "workspace_id": MY_WORKSPACE,
            "user_id": user.id,
            "scope": self.scope,
            "include_dismissed": self.include_dismissed,
            "sections": [dict(row) for row in by_key.values()],
            "by_key": by_key,
        }

    monkeypatch.setattr(TodayProjection, "snapshot", snapshot)
    feed = AsyncMock(side_effect=lambda *_args, **_kwargs: state.personal_feed)
    priorities = AsyncMock(side_effect=lambda *_args: state.other_priority)
    monkeypatch.setattr(today_feed, "personal_fresh_feed", feed)
    monkeypatch.setattr(today_agenda, "other_workspace_priorities", priorities)

    state.runs = AsyncMock(return_value={"items": []})
    monkeypatch.setattr(task_run_window, "grouped_run_window", state.runs)

    async def get(query=""):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture.test") as client:
            response = await client.get("/web/" + query)
        assert response.status_code == 200
        return response.text

    state.get = get
    return state


def _activate_foreign(site):
    site.personal_feed["items"] = [
        {
            "workspace_id": OTHER_WORKSPACE,
            "workspace_label": "Рабочее",
            "run_id": RESULT_ID,
            "task_id": TASK_ID,
            "title": ANOTHER_RESULT,
            "origin_label": "Расписание",
            "href": None,
        },
    ]
    site.other_priority["items"] = [
        {
            "workspace_id": OTHER_WORKSPACE,
            "workspace_label": "Рабочее",
            "task_id": 15,
            "title": ANOTHER_TASK,
            "late": True,
        },
    ]


@pytest.mark.asyncio
async def test_empty_workspace_has_one_card_and_no_personal_vk_breadcrumb(site):
    html = await site.get()
    doc = BeautifulSoup(html, "html.parser")
    only = doc.select_one("[data-today-onboarding-only][data-workspace-id='11']")
    assert only
    assert len(doc.select("[data-home-next-step]")) == 1 and "С чего начать" in only.get_text()
    assert only.select_one('a[href="/web/tasks"]')
    assert not only.select_one('a[href="/web/tasks/new"]')
    assert not only.select('a[href="/web/sources"]')
    agent = only.select_one('button[data-ask-agent-trigger][data-page-context="new_task"]')
    assert agent is not None and "Поручить агенту" in agent.get_text()
    assert not agent.has_attr("data-context-id")
    assert not doc.select(
        "[data-today-section],[data-today-toolbar],[data-today-other-workspaces],[data-services-panel]"
    )
    assert WARNING not in html
    dock = json.loads(doc.select_one("[data-dock-context-data]").string)
    assert [s["label"] for s in dock["suggestions"]] == [
        "Мониторинг соцсетей",
        "Разбор почты и переписки",
        "Поиск и обзор в интернете",
        "Подобрать первую задачу",
    ]
    assert doc.select_one('a[href="/web/settings?tab=account"]')
    assert [query.await_count for query in site.task_reads] == [4, 5]
    site.schedules.assert_awaited_once()
    site.source_read.assert_called_once_with(tenant_id=MY_WORKSPACE)
    site.service_panel.assert_not_awaited()


@pytest.mark.asyncio
async def test_authorized_other_work_remains_separate_from_first_steps(site):
    _activate_foreign(site)
    doc = BeautifulSoup(await site.get("?scope=team"), "html.parser")
    assert doc.select_one("[data-today-onboarding-only]")
    first = doc.select_one("[data-home-next-step]").get_text()
    assert ANOTHER_RESULT not in first and ANOTHER_TASK not in first
    other = doc.select_one("[data-today-other-workspaces]")
    assert ANOTHER_RESULT in other.get_text() and ANOTHER_TASK in other.get_text()
    assert other.select_one('form[action="/web/today/tasks/12/15/open"] input[value="fixture-csrf"]')
    result = other.select_one(f'[data-fresh-run="{RESULT_ID}"]')
    open_form = result.select_one(f'form[action="/web/today/tasks/{OTHER_WORKSPACE}/{TASK_ID}/open"]')
    assert open_form is not None
    assert open_form.select_one(f'input[name="run_id"][value="{RESULT_ID}"]')
    assert open_form.select_one('input[name="_csrf"][value="fixture-csrf"]')
    assert open_form.select_one('input[name="destination"][value="results"]')
    assert not result.select('form[action*="/seen"]')
    assert not result.select("[data-task-results-run-id], [data-task-results-open]")
    assert not doc.select('[data-today-section="brief"],[data-agenda-group]')


@pytest.mark.asyncio
async def test_unknown_other_priorities_are_disclosed_without_a_zero_panel(site):
    site.other_priority["partial"] = True
    doc = BeautifulSoup(await site.get(), "html.parser")
    assert doc.select_one("[data-today-onboarding-only]")
    assert not doc.select("[data-today-other-workspaces], [data-today-section]")
    assert (
        "Не удалось проверить все другие пространства"
        in doc.select_one("[data-today-onboarding-only] p[role='status']").get_text()
    )


@pytest.mark.asyncio
async def test_read_only_does_not_offer_onboarding_writes_or_probe_for_them(site):
    site.grants = frozenset({("plannertask", ActionType.VIEW)})
    site.status_overrides["today_plan"] = {"status": "denied", "reason": "Недостаточно прав", "meta": None}
    html = await site.get()
    doc = BeautifulSoup(html, "html.parser")
    assert not doc.select("[data-today-onboarding-only],[data-home-next-step],a[href='/web/tasks/new']")
    assert WARNING not in html
    # Canonical read permission may load schedules, but never runs the create/emptiness probe.
    assert [query.await_count for query in site.task_reads] == [4]
    site.schedules.assert_awaited_once()
    site.source_read.assert_not_called()
    site.service_panel.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["existing_task", "source_error", "plan_error", "partial_replies", "feed_partial", "local_alert"]
)
async def test_existing_or_unverified_activity_never_becomes_first_step_only(site, case):
    if case == "existing_task":
        # First-step task evidence includes closed and tasks outside the Mine scope.
        site.visible_tasks = True
    elif case == "source_error":
        site.source_count = SQLAlchemyError("synthetic count unavailable")
    elif case == "plan_error":
        site.status_overrides["today_plan"] = {"status": "unavailable", "reason": "План не проверен"}
    elif case == "partial_replies":
        site.status_overrides["awaiting_reply"] = {"status": "ok", "reason": "Часть ответов не проверена"}
    elif case == "feed_partial":
        site.personal_feed["status"] = "partial"
    else:
        site.workspace_connections.append(_workspace_notice())
    html = await site.get()
    doc = BeautifulSoup(html, "html.parser")
    assert not doc.select("[data-today-onboarding-only]")
    assert doc.select_one('[data-today-section="brief"]')
    assert WARNING not in html
    if case == "local_alert":
        assert "Рабочее подключение" in doc.select_one('[data-today-section="attention"]').get_text()
    if case == "plan_error":
        assert doc.find(attrs={"data-today-section-unavailable": "today_plan"})


@pytest.mark.asyncio
async def test_visible_canonical_schedule_prevents_first_step_only_even_without_sources(site):
    site.schedule_rows.append((21, datetime.now(timezone.utc) + timedelta(days=4)))
    doc = BeautifulSoup(await site.get(), "html.parser")
    assert doc.select_one('[data-today-section="brief"]')
    assert not doc.select("[data-today-onboarding-only]")
    site.schedules.assert_awaited_once()
    query = str(site.schedules.await_args.args[0]).lower()
    assert "task_triggers" in query and "agent_tasks" not in query and "agent_task_sources" not in query
    # A confirmed upcoming schedule short-circuits the extra first-task existence probe.
    assert [query.await_count for query in site.task_reads] == [4]


def _workspace_notice(i=23):
    return NS(
        tenant_id=MY_WORKSPACE, id=i, platform="email", provider_id="imap", label="Рабочее подключение", state="reauth"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["dismissed", "snoozed"])
async def test_irrelevant_personal_notice_never_counts_as_hidden_local_work(site, state):
    site.actor_states[PERSONAL_KEY] = {
        "state": state,
        "until_iso": (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat() if state == "snoozed" else None,
    }
    for query in ("", "?show_dismissed=1"):
        html = await site.get(query)
        doc = BeautifulSoup(html, "html.parser")
        assert doc.select_one("[data-today-onboarding-only]")
        assert not doc.select("[data-today-section], [data-today-toolbar]")
        assert WARNING not in html


@pytest.mark.asyncio
async def test_hidden_relevant_workspace_notice_does_not_become_a_new_workspace(site):
    site.workspace_connections.append(_workspace_notice())
    key = f"attention:ws_conn:{MY_WORKSPACE}:23"
    site.actor_states[key] = {"state": "dismissed"}
    hidden = BeautifulSoup(await site.get(), "html.parser")
    assert not hidden.select("[data-today-onboarding-only]")
    assert not hidden.select(f'[data-today-item="{key}"]')
    requested = BeautifulSoup(await site.get("?show_dismissed=1"), "html.parser")
    assert requested.select_one(f'[data-today-item="{key}"]')


@pytest.mark.asyncio
async def test_unrelated_personal_notice_does_not_consume_workspace_warning_capacity(site):
    site.workspace_connections.extend(_workspace_notice(i) for i in range(1, PROVIDER_LIMIT + 1))
    doc = BeautifulSoup(await site.get(), "html.parser")
    assert len(doc.select('[data-today-section="attention"] [data-today-item]')) == PROVIDER_LIMIT


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["read_failed", "malformed_response"])
async def test_permitted_unverified_run_window_does_not_prove_empty(site, cause):
    if cause == "read_failed":
        site.runs.side_effect = SQLAlchemyError("synthetic run read unavailable")
    else:
        site.runs.return_value = {"items": None}
    doc = BeautifulSoup(await site.get(), "html.parser")
    assert not doc.select("[data-today-onboarding-only]")
    assert doc.select_one('[data-today-runs-unavailable][role="status"]')
    site.runs.assert_awaited_once_with(hours=24, limit=6)

    site.runs.side_effect = None
    site.runs.return_value = {"items": []}
    verified = BeautifulSoup(await site.get(), "html.parser")
    assert verified.select_one("[data-today-onboarding-only]")
    assert not verified.select("[data-today-runs-unavailable]")


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(1440, 900), (390, 844)])
async def test_compact_card_and_foreign_result_in_both_themes(site, size):
    from playwright.async_api import async_playwright, expect

    _activate_foreign(site)
    html = await site.get()
    network_writes = []

    async def serve(route):
        url = urlsplit(route.request.url)
        if route.request.method != "GET":
            network_writes.append(route.request.method)
            return await route.abort()
        if url.netloc == "fixture.test":
            if url.path == "/web/":
                return await route.fulfill(content_type="text/html; charset=utf-8", body=html)
            if url.path.startswith("/static/"):
                asset = ROOT / "app" / url.path.lstrip("/")
                if asset.is_file():
                    return await route.fulfill(path=str(asset))
        return await route.abort()

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"))
        try:
            context = await browser.new_context(
                viewport={"width": size[0], "height": size[1]},
                has_touch=size[0] < 600,
                reduced_motion="reduce",
            )
            context.set_default_timeout(4000)
            await context.route("**/*", serve)
            page = await context.new_page()
            await page.goto("http://fixture.test/web/", wait_until="load")
            for theme in ("light", "dark"):
                await page.evaluate("(mode) => window.AppTheme.setMode(mode)", theme)
                assert await page.evaluate("window.AppTheme.isDark") is (theme == "dark")
                await expect(page.get_by_role("link", name="Открыть задачи", exact=True)).to_be_visible()
                await expect(page.get_by_role("button", name="Поручить агенту", exact=True)).to_be_visible()
                await expect(page.get_by_role("link", name="Подключить источник", exact=True)).to_have_count(0)
                await expect(
                    page.locator(f"[data-today-other-workspaces] [data-fresh-run='{RESULT_ID}']")
                ).to_be_visible()
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert not network_writes
        finally:
            await browser.close()
