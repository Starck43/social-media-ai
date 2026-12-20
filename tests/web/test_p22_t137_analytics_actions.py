"""T137: actor-scoped controls and real rendered detail; no DB, accounts or providers."""

import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

from app.services.ai.analysis_render import render_analysis
from app.services.workspace import analytics_actions as actions
from app.web.analytics import _safe_analysis_list_return
from app.web.deps import templates

__source_only__ = True
STATIC = Path(__file__).resolve().parents[2] / "app/static"
BACK = "/web/analytics?group_by=days&days=30"


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("exact", (True, True)),
        ("closed", (False, True)),
        ("busy", (True, False)),
        ("no_delete", (True, False)),
        ("detached", None),
        ("wrong_artifact", None),
        ("wrong_source", None),
        ("source_revoked", None),
        ("foreign_tenant", None),
        ("no_edit", None),
        ("membership_revoked", None),
    ],
)
@pytest.mark.asyncio
async def test_producing_task_gate(monkeypatch, case, expected):
    source = 8
    a = NS(tenant_id=4, id=16, source_id=source, producer_job_id=None if case == "detached" else 7)
    run = NS(
        task_id=21,
        admitted_inputs_encrypted="fixture",
        result={
            "artifacts": {
                "step": [
                    {
                        "id": 17 if case == "wrong_artifact" else a.id,
                        "kind": "analysis",
                        "source_ids": [99] if case == "wrong_source" else [source],
                    }
                ]
            }
        },
    )

    @asynccontextmanager
    async def transaction():
        yield

    session = NS(begin=transaction, scalar=AsyncMock(side_effect=[run, 80 if case == "busy" else None]))

    @asynccontextmanager
    async def session_maker():
        yield session

    monkeypatch.setattr(actions, "async_session_maker", session_maker)
    actor = AsyncMock(return_value=(3 if case == "foreign_tenant" else 4, 11, "owner"))
    if case == "membership_revoked":
        actor.side_effect = PermissionError("revoked")
    monkeypatch.setattr(actions.task_service, "action_actor", actor)
    monkeypatch.setattr(
        actions.task_service, "_task", AsyncMock(return_value=NS(id=21, status="done" if case == "closed" else "open"))
    )
    monkeypatch.setattr(actions, "may_edit_plan", AsyncMock(return_value=case != "no_edit"))
    monkeypatch.setattr(
        actions, "_permits", lambda _i, _r, right: case != "no_delete" or right != actions.ActionType.DELETE
    )
    monkeypatch.setattr(
        actions, "_run_allowed_sources", AsyncMock(return_value=set() if case == "source_revoked" else {source})
    )
    result = await actions.producing_task_actions(a)
    assert result == (None if expected is None else {"task_id": 21, "edit": expected[0], "delete": expected[1]})


def detail(task_actions):
    display = render_analysis(
        {"analysis_title": "Дизайн интерьеров и карьерные возможности " * 4, "analysis_summary": "Пример анализа."}
    )
    return templates.env.get_template("web/analytics_detail.html").render(
        request=NS(query_params={}),
        user=NS(username="Мария", has_admin_access=lambda: False),
        url_for=lambda endpoint, path: "/static/" + path,
        static_v=lambda path: "/static/" + path,
        _tz="Europe/Moscow",
        section="analytics",
        task_actions=task_actions,
        display=display,
        analysis=NS(id=16, analysis_date=None, source=NS(name="Источник")),
        platform_name="VK",
        back_url=BACK,
        analytics_list_return=BACK,
        back_label="К списку анализов",
        handoff_available=True,
        perms=NS(can=lambda *args: True, can_open_chat=False, can_manage_workspace=lambda _id: False),
        csrf="fixture",
        tenant=NS(id=4, name="Пример"),
    )


@pytest.mark.parametrize(
    "value",
    [
        BACK,
        "//example.invalid/web/analytics",
        "/analytics/16/delete",
        "/web/tasks/21",
        "https://example.invalid/web/analytics",
    ],
)
def test_return_only_to_filtered_analytics_list(value):
    assert _safe_analysis_list_return(value) == (BACK if value == BACK else None)


def test_detached_keeps_creation_without_destructive_fallback():
    soup = BeautifulSoup(detail(None), "html.parser")
    nav = soup.select_one('nav[aria-label="Навигация анализа"]')
    assert nav.select_one('a[href^="/web/tasks/new"]')
    assert not nav.select_one('form, a[href$="edit=1"]')
    assert nav.find("a", href=BACK)


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_detail_layout_edit_and_single_confirm(width, theme):
    html = detail({"task_id": 21, "edit": True, "delete": True})
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        try:
            page = browser.new_page(viewport={"width": width, "height": 900}, color_scheme=theme)
            posts = []

            def serve(route):
                if route.request.method == "POST":
                    posts.append((route.request.url, parse_qs(route.request.post_data or "")))
                    route.fulfill(body="ok")
                elif route.request.url == "http://fixture.test/analytics/16":
                    route.fulfill(content_type="text/html; charset=utf-8", body=html)
                elif route.request.url.startswith("http://fixture.test/static/"):
                    rel = route.request.url.split("/static/", 1)[1].split("?")[0]
                    route.fulfill(path=STATIC / rel) if (STATIC / rel).is_file() else route.abort()
                else:
                    route.abort()

            page.route("**/*", serve)
            page.goto("http://fixture.test/analytics/16")
            page.evaluate("(theme) => document.documentElement.classList.toggle('dark', theme === 'dark')", theme)
            heading = page.locator("#page-heading")
            assert heading.evaluate("e => getComputedStyle(e).fontSize") == ("28px" if width == 390 else "36px")
            for section in ("tasks", "sources", "scenarios", "analytics"):
                page.evaluate("(s) => document.body.dataset.shellSection = s", section)
                assert heading.evaluate("e => getComputedStyle(e).fontSize") == ("28px" if width == 390 else "36px")
            nav = page.locator('nav[aria-label="Навигация анализа"]')
            assert (
                nav.get_by_role("link", name="Редактировать задачу №21").get_attribute("href") == "/web/tasks/21?edit=1"
            )
            assert nav.get_by_role("link", name="К списку анализов", exact=False).get_attribute("href") == BACK
            button = nav.get_by_role("button", name="Удалить анализ из задачи")
            assert nav.evaluate("e => e.scrollWidth <= e.clientWidth")
            assert heading.evaluate("e => e.scrollWidth <= e.clientWidth")
            button.click()
            assert page.locator("#ui-confirm").is_visible()
            page.keyboard.press("Escape")
            assert not page.locator("#ui-confirm").is_visible()
            assert button.evaluate("e => document.activeElement === e") and not posts
            button.click()
            with page.expect_request(lambda req: req.method == "POST"):
                page.locator("[data-confirm-accept]").click()
            assert posts == [
                (
                    "http://fixture.test/web/tasks/21/results/delete",
                    {
                        "_csrf": ["fixture"],
                        "kind": ["analysis"],
                        "item_id": ["16"],
                        "confirm": ["yes"],
                        "return_to": [BACK],
                    },
                )
            ]
        finally:
            browser.close()
