"""Contextual source onboarding contract, with entirely synthetic records."""

import os
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from app.types import SourceType
from app.web import sources as sources_view
from app.web.section_services import services_for_section
from tests.unit_web.test_p22_t103_source_detail import render
from tests.unit_web.test_p22_t48_source_management import ROOT, Perms, _connection, _table_context
from tests.unit_web.test_q_33_menu_and_connect import _editor_markup

__source_only__ = True


@pytest.mark.parametrize("permitted", [False, True])
def test_empty_catalog_only_offers_source_creation_to_creators(permitted):
    page = BeautifulSoup(
        render("sources", **_table_context(sources=[], perms=Perms(permitted))),
        "html.parser",
    )
    card = page.select_one("[data-sources-empty-card]")
    assert card is not None
    cta = card.select_one("a")
    if permitted:
        assert cta["href"] == "/web/sources/new"
        assert cta.get_text(strip=True) == "Создать источник"
    else:
        assert cta is None
    assert not page.select(
        "[data-source-search], [data-source-filter], [data-sources-connect-panel], [data-task-type-connect-sources]"
    )


def test_partial_inventory_is_not_presented_as_confirmed_empty():
    page = BeautifulSoup(render("sources", **_table_context(sources=[], limited=True)), "html.parser")
    assert page.select_one("[data-sources-empty-card]") is None
    assert "Состояние списка может быть неполным." in page.get_text()


async def test_source_create_route_checks_permissions_before_catalog_lookup(monkeypatch):
    platforms = AsyncMock(return_value=[])
    monkeypatch.setattr(sources_view, "_platforms", platforms)
    req = NS(state=NS(web_perms=Perms(False)), session={})
    denied = await sources_view.source_create_form(req)
    platforms.assert_not_awaited()
    assert denied.headers["location"] == "/web/sources"


def test_new_source_form_posts_through_the_existing_gated_route():
    page = BeautifulSoup(
        render(
            "source_create",
            platforms=[NS(name="ВКонтакте", platform_type=NS(db_value="vk"))],
            source_types=[next(kind for kind in SourceType if kind.db_value == "group")],
            source_field_rules={"platforms": {"vk": {"source_types": ["group"]}}},
        ),
        "html.parser",
    )
    form = page.select_one("form[data-source-create-form]")
    assert (form["method"], form["action"]) == ("post", "/web/sources")
    assert form.select_one('input[name="_csrf"]')["value"]
    assert form.select_one('input[name="next"]')["value"] == "/web/sources/new"
    assert form.select_one('input[name="external_id"]').has_attr("required")
    assert "club123" in page.get_text() and "@example_channel" in page.get_text()
    assert "https://" not in form.select_one('input[name="external_id"]')["placeholder"]


@pytest.mark.parametrize("viewer", [3, 4])
def test_external_sources_sidebar_never_lets_a_peer_reconnect_another_owners_vk(viewer):
    page = BeautifulSoup(
        render(
            owner_connection=_connection(),
            source_owner_id=3,
            viewer_id=viewer,
            mode=NS(is_push=False, label="Автоматически", hint=""),
        ),
        "html.parser",
    )
    sidebar = page.select_one(".source-detail-sidebar")
    assert "Внешние источники" in sidebar.get_text()
    assert bool(sidebar.select_one("[data-vk-reconnect]")) is (viewer == 3)


def test_connectors_live_in_the_relevant_task_wizard_steps():
    page = BeautifulSoup(_editor_markup(False), "html.parser")
    assert not page.select('[data-task-step="type"] [data-dialog-open], #context-panel [data-source-connect]')
    for step, expected in (("platform", {"vk", "telegram"}), ("mail", {"email", "telegram"}), ("web", set())):
        assert {
            node["data-source-connect"] for node in page.select(f'[data-task-step="{step}"] [data-source-connect]')
        } == expected


@pytest.mark.parametrize(("width", "theme"), [(1440, "light"), (390, "dark")])
def test_first_source_browser_opens_the_form_and_filters_platform_types(width, theme):
    group = next(kind for kind in SourceType if kind.db_value == "group")
    channel = next(kind for kind in SourceType if kind.db_value == "channel")
    catalog = render("sources", **_table_context(sources=[]))
    form = render(
        "source_create",
        platforms=[
            NS(name="ВКонтакте", platform_type=NS(db_value="vk")),
            NS(name="Telegram", platform_type=NS(db_value="telegram")),
        ],
        source_types=[group, channel],
        source_field_rules={
            "platforms": {"vk": {"source_types": ["group"]}, "telegram": {"source_types": ["channel"]}}
        },
    )

    def serve(route):
        path = urlsplit(route.request.url).path
        if path == "/web/sources":
            return route.fulfill(content_type="text/html", body=catalog)
        if path == "/web/sources/new":
            return route.fulfill(content_type="text/html", body=form)
        if path.startswith("/static/") and (ROOT / "app" / path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / path[1:])
        return route.abort()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": width, "height": 850})
        page.route("**/*", serve)
        page.goto("https://app.invalid/web/sources")
        page.evaluate("theme => window.AppTheme.setMode(theme)", theme)
        expect(page.locator("[data-source-filter], [data-source-search]")).to_have_count(0)
        page.get_by_role("link", name="Создать источник").press("Enter")
        expect(page).to_have_url("https://app.invalid/web/sources/new")
        kinds = page.locator('select[name="source_type"]')
        expect(kinds).to_have_value("group")
        page.locator('select[name="platform"]').select_option("telegram")
        expect(kinds).to_have_value("channel")
        expect(kinds.locator('option[value="group"]')).to_be_disabled()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.get_by_role("link", name="Отмена").click()
        expect(page).to_have_url("https://app.invalid/web/sources")
        browser.close()


@pytest.mark.parametrize("blocked", ["unavailable", "unknown", "connected", None])
def test_calendar_connectors_are_only_for_actionable_saved_or_missing_access(blocked):
    page = BeautifulSoup(
        _editor_markup(
            False,
            section_services=services_for_section("tasks"),
            connector_states={"google_calendar": blocked, "yandex_calendar": "saved"},
        ),
        "html.parser",
    )
    actions = page.select_one('[data-task-step="work"] [data-work-calendar-connectors]')
    assert actions.has_attr("hidden")
    assert [row["data-source-connect"] for row in actions.select("[data-source-connect]")] == ["yandex_calendar"]
    assert not page.select('[data-task-step]:not([data-task-step="work"]) [data-source-connect$="_calendar"]')


def test_calendar_connectors_follow_scope_and_keep_the_task_draft():
    editor_url = "https://app.invalid/web/tasks/new"
    html = _editor_markup(
        False,
        section_services=services_for_section("tasks"),
        connector_states={"google_calendar": "add", "yandex_calendar": "renew"},
    )
    requests = []

    def serve(route):
        request = route.request
        path = urlsplit(request.url).path
        if request.url == editor_url:
            return route.fulfill(content_type="text/html", body=html)
        if path == "/web/settings":
            platform = request.headers["x-source-connect"]
            requests.append(platform)
            return route.fulfill(
                content_type="text/html",
                body=f'<section data-connector-platform="{platform}" data-service-state="add">Подключение</section>',
            )
        if path.startswith("/static/") and (ROOT / "app" / path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / path[1:])
        return route.abort()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page()
        page.route("**/*", serve)
        page.goto(editor_url)
        title = page.locator("#create-title")
        title.fill("Черновик среды")
        page.get_by_role("button", name="Мастер настройки", exact=True).click()
        page.locator('input[name="task_type"][value="work"]').check()
        page.locator('[data-task-step="type"] [data-task-next]').click()
        actions = page.locator("[data-work-calendar-connectors]")
        expect(actions).to_be_hidden()
        assert not requests
        page.locator("#work-scope-trigger").click()
        page.locator('#work-scope-popover [data-popover-option="calendar"]').click()
        expect(actions.locator("[data-source-connect]")).to_have_count(2)
        launcher = actions.locator('[data-source-connect="yandex_calendar"]')
        expect(launcher).to_be_visible()
        launcher.click()
        dialog = page.locator("#source-connect-dialog")
        expect(dialog.locator('[data-connector-platform="yandex_calendar"]')).to_be_visible()
        page.keyboard.press("Escape")
        expect(launcher).to_be_focused()
        expect(title).to_have_value("Черновик среды")
        expect(page).to_have_url(editor_url)
        page.locator("#work-scope-trigger").click()
        page.locator('#work-scope-popover [data-popover-option="mine"]').click()
        expect(actions).to_be_hidden()
        assert requests == ["yandex_calendar"]
        browser.close()
