"""DB-exempt unit and browser checks for left-menu empty welcome cards and right services sidebars."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, StrictUndefined, select_autoescape
from starlette.datastructures import URL

from app.services.social.connections import CONNECTIONS_BY_PLATFORM
from app.web.section_services import (
    INTERACTIVE_PLATFORMS,
    SECTION_SERVICE_PROFILES,
    section_panel_meta,
    section_service_context,
    services_for_section,
)

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def _env(use_real_base: bool = False) -> Environment:
    loaders = [FileSystemLoader(ROOT / "app/web/templates")]
    if not use_real_base:
        loaders.insert(
            0,
            DictLoader(
                {
                    "web/base.html": (
                        "{% from 'web/_icons.html' import icon %}"
                        "<div id='page-actions'>{% block page_actions %}{% endblock %}</div>"
                        "<main id='page-content'>{% block content %}{% endblock %}</main>"
                    )
                }
            ),
        )
    env = Environment(
        loader=ChoiceLoader(loaders),
        autoescape=select_autoescape(("html", "htm", "xml"), default_for_string=True),
        undefined=StrictUndefined,
        extensions=["jinja2.ext.do"],
    )
    env.filters["ui_label"] = str
    env.filters["human_dt"] = lambda value, **kwargs: str(value or "")
    env.filters["source_badge"] = lambda value: str(value or "")
    env.globals["static_v"] = lambda path: "/static/" + path
    env.globals["url_for"] = lambda name, path="": "/static/" + path
    env.globals["plural"] = lambda n, a, b, c: a
    return env


def test_section_service_profiles_cover_left_menu_with_valid_interactive_platforms():
    expected_sections = {
        "dashboard",
        "tasks",
        "analytics",
        "digests",
        "scenarios",
        "communications",
        "contacts",
        "documents",
        "knowledge",
        "files",
        "cases",
    }
    assert set(SECTION_SERVICE_PROFILES) == expected_sections
    for key, profile in SECTION_SERVICE_PROFILES.items():
        assert profile.panel_title
        assert profile.panel_hint
        assert len(profile.platforms) >= 2
        assert len(set(profile.platforms)) == len(profile.platforms)
        specs = services_for_section(key)
        assert [s.platform for s in specs] == list(profile.platforms)
        for platform in profile.platforms:
            assert platform in INTERACTIVE_PLATFORMS
            assert platform in CONNECTIONS_BY_PLATFORM
        meta = section_panel_meta(key)
        assert meta["services_panel_title"] == profile.panel_title
        assert meta["services_panel_hint"] == profile.panel_hint
        assert len(meta["section_services"]) == len(profile.platforms)


def test_all_empty_left_menu_templates_render_welcome_card_and_right_services_sidebar():
    env = _env()
    perms = NS(
        can_open_chat=True,
        can=lambda *a: True,
        can_manage_workspace=lambda *a: True,
        is_owner=True,
        workspace_role="OWNER",
    )
    base_req = NS(url=NS(path="/web/test", query=""), query_params={})
    base_user = NS(id=1, username="alice", role=None, has_admin_access=lambda: False)
    base_tenant = NS(id=7, name="Demo")

    cases = [
        (
            "dashboard",
            "web/dashboard.html",
            {
                "request": base_req,
                "is_superuser": False,
                "perms": perms,
                "csrf": "tok",
                "offer": NS(analytics=True, digests=False),
                "recent_results": [],
                "next_step": NS(label="Создать задачу", href="/web/tasks/new"),
            },
            "data-home-next-step",
        ),
        (
            "tasks",
            "web/task_hub.html",
            {
                "request": base_req,
                "user": base_user,
                "tenant": base_tenant,
                "perms": perms,
                "section": "tasks",
                "page": {
                    "items": [],
                    "scope": "mine",
                    "status_filter": "open",
                    "priority_filter": "",
                    "can_team": True,
                    "next_before_id": None,
                },
                "active_filters": [],
                "boundary": "cloud",
                "decisions": {"total": 0, "items": []},
                "proposals": None,
                "tracker": None,
                "can_create": True,
                "csrf": "tok",
                "connector_states": {"vk": "connected", "telegram": "add"},
            },
            "data-task-hub-empty",
        ),
        (
            "analytics",
            "web/analytics.html",
            {
                "request": base_req,
                "user": base_user,
                "tenant": base_tenant,
                "perms": perms,
                "section": "analytics",
                "analytics": NS(
                    kpis=NS(total_analyses=0, total_posts=0, peak_users=0, cost_usd=0.0),
                    chains=[],
                    sentiment_by_user=[],
                    activity_by_user=[],
                ),
                "grouped_data": NS(groups=[]),
                "days": "30",
                "periods": [("30", "30 дней")],
                "is_superuser": False,
                "tenants": [],
                "filter_tenant_id": None,
                "chains_url": "/web/analytics/chains",
                "connector_states": {"vk": "renew"},
            },
            "data-analytics-empty",
        ),
        (
            "digests",
            "web/digests.html",
            {
                "request": base_req,
                "perms": perms,
                "csrf": "tok",
                "can_view": True,
                "can_create": True,
                "subscriptions": [],
                "available_tasks": [],
                "history": [],
                "runs": [],
                "preview_text": None,
                "periods": [("day", "День")],
                "connector_states": {"telegram": "connected", "email": "add"},
            },
            "data-digests-empty",
        ),
        (
            "scenarios",
            "web/scenarios.html",
            {
                "request": base_req,
                "user": base_user,
                "tenant": base_tenant,
                "perms": perms,
                "section": "scenarios",
                "can_create": True,
                "can_create_task": True,
                "has_scenarios": False,
                "scenario_groups": [],
            },
            "data-scenarios-empty",
        ),
        (
            "communications",
            "web/communications.html",
            {
                "request": base_req,
                "user": base_user,
                "tenant": base_tenant,
                "perms": perms,
                "section": "communications",
                "active_tab": "inbox",
                "boundary": "cloud",
                "inbox_threads": [],
                "inbox_load_error": False,
                "triage_load_error": False,
                "communications_data": None,
                "inbox_filter_active": False,
                "can_connect_messages": True,
                "evidence_rows": [],
                "triage_counts": {},
                "triage_labels": {},
                "contact_id_filter": None,
                "is_read_filter": None,
                "is_archived_filter": None,
                "channel_filter": "",
                "triage_category_filter": "",
                "q": "",
                "selected_thread_detail": None,
                "merge_suggestions": [],
                "next_before_id": None,
                "csrf": "tok",
            },
            "data-communications-empty",
        ),
        (
            "contacts",
            "web/contacts.html",
            {
                "request": base_req,
                "perms": perms,
                "items": [],
                "next_before_id": None,
                "can_update": False,
                "csrf": "tok",
            },
            "data-contacts-empty",
        ),
        (
            "documents",
            "web/documents.html",
            {
                "request": base_req,
                "boundary": "cloud",
                "evidence_rows": [],
                "source_types": [],
                "entry_result": None,
                "entry_error": None,
                "can_create_task": True,
            },
            "data-evidence-empty",
        ),
        (
            "knowledge",
            "web/knowledge.html",
            {
                "request": base_req,
                "boundary": "cloud",
                "q": "",
                "evidence_rows": [],
                "source_types": [],
                "entry_result": None,
                "entry_error": None,
                "can_create_task": True,
            },
            "data-evidence-empty",
        ),
        (
            "files",
            "web/file_catalog.html",
            {
                "request": base_req,
                "mounts": [],
                "selected": None,
                "files": [],
                "q": "",
                "lifecycle": "",
                "next_url": None,
                "after": 0,
                "scan_message": None,
            },
            "data-file-catalog-empty",
        ),
        (
            "cases",
            "web/cases.html",
            {
                "request": base_req,
                "perms": perms,
                "boundary": "cloud",
                "evidence_rows": [],
                "capability_states": [],
            },
            "data-evidence-empty",
        ),
    ]

    assert {case[0] for case in cases} == set(SECTION_SERVICE_PROFILES)
    for section_key, tpl_name, ctx, marker in cases:
        # Production supplies the service catalog and authorized status projection.
        ctx.update(section_panel_meta(section_key))
        ctx.setdefault("connector_states", {p: "add" for p in SECTION_SERVICE_PROFILES[section_key].platforms})
        html = env.get_template(tpl_name).render(**ctx)
        assert marker in html, f"{section_key} missing {marker}"
        assert "data-empty-services-layout" in html, f"{section_key} missing layout wrapper"
        assert "data-services-panel" in html, f"{section_key} missing right services panel"
        assert "data-services-panel-toggle" in html, f"{section_key} missing header toggle"
        assert "ui-empty-card--welcome" in html, f"{section_key} missing welcome card styling"
        assert "ui-welcome-steps" in html, f"{section_key} missing 3-step welcome strip"
        assert 'data-dialog-open="source-connect-dialog"' in html, f"{section_key} missing connect dialog buttons"
        assert "data-empty-services-dialog" in html, f"{section_key} missing mobile services drawer"

        if section_key == "communications":
            for tab in ("inbox", "outbox"):
                readonly_ctx = ctx | {"can_connect_messages": False, "active_tab": tab}
                readonly = env.get_template(tpl_name).render(**readonly_ctx)
                hidden = BeautifulSoup(readonly, "html.parser")
                # The shell header's generic toggle is a different attribute; JS hides it
                # when no panel exists. Test the sidebar markup, not a prefix substring.
                assert not hidden.select("[data-services-panel], [data-empty-services-dialog]")
                assert not hidden.select('[data-dialog-open="source-connect-dialog"], .empty-services-all-link')
                assert "Подключить сообщения" not in readonly

                # An unknown service remains visible but cannot offer a connection to a reader.
                unknown_states = ctx["connector_states"] | {"telegram": "unknown"}
                with_unknown = env.get_template(tpl_name).render(**(readonly_ctx | {"connector_states": unknown_states}))
                readonly_panel = BeautifulSoup(with_unknown, "html.parser").select_one("[data-services-panel]")
                assert readonly_panel is not None
                assert "Только просмотр" in readonly_panel.get_text()
                unknown = readonly_panel.select_one('[data-service-state="unknown"]')
                assert unknown is not None and unknown.find_parent("button") is None
                assert not readonly_panel.select("[data-source-connect], .empty-services-all-link")
                assert "Посмотреть каналы" in with_unknown


@pytest.mark.asyncio
async def test_status_read_failure_keeps_catalog_but_never_advertises_add(monkeypatch):
    from app.web import source_connect

    read = AsyncMock(side_effect=RuntimeError("status store unavailable"))
    monkeypatch.setattr(source_connect, "panel_states", read)
    request = NS(state=NS(web_user=NS(id=1), tenant_id=7))
    ctx = await section_service_context(request, "analytics")
    read.assert_awaited_once_with(request)
    panel = _env().get_template("web/_empty_services_sidebar.html").module.services_sidebar
    html = panel(ctx["section_services"], ctx["connector_states"])
    assert "ВКонтакте" in html
    assert 'data-service-state="unknown"' in html
    assert "data-source-connect=" not in html
    assert 'data-service-state="add"' not in html


def test_missing_state_is_not_a_connect_action():
    panel = _env().get_template("web/_empty_services_sidebar.html").module.services_sidebar
    markup = BeautifulSoup(
        panel(services_for_section("analytics"), {"vk": "add", "email": "unavailable"}), "html.parser"
    )
    for surface in markup.select("[data-services-panel], [data-empty-services-dialog]"):
        assert surface.select_one('[data-source-connect="vk"] [data-service-state="add"]')
        indicator = surface.select_one('[data-service-state="unknown"]')
        assert indicator and not indicator.find_parent("button")
        assert not surface.select_one('[data-service-state="unavailable"]')


def test_populated_contacts_and_analytics_omit_empty_services_sidebar():
    env = _env()
    perms = NS(can_open_chat=True, can=lambda *a: True)
    req = NS(url=NS(path="/web/contacts", query=""), query_params={})
    contacts_html = env.get_template("web/contacts.html").render(
        request=req,
        perms=perms,
        items=[NS(id=1, display_name="Иван", preferred_channel="email", standing="normal")],
        next_before_id=None,
        can_update=False,
        csrf="tok",
    )
    assert "data-services-panel" not in contacts_html
    assert "data-empty-services-layout" not in contacts_html

    analytics_html = env.get_template("web/analytics.html").render(
        request=NS(url=URL("/web/analytics"), query_params={}),
        tenant=NS(name="Demo"),
        is_superuser=False,
        periods=[("30", "30 дней")],
        days="30",
        perms=perms,
        analytics=NS(
            kpis=NS(total_analyses=1, total_posts=1, peak_users=1, cost_usd=0.0),
            chains=[],
            activity_by_user=[],
            sentiment_by_user=[],
            entities=[],
            topics=[],
            engagement=None,
            llm=NS(providers={}),
        ),
        grouped_data=NS(
            visible_axes=["themes"],
            axis="themes",
            axis_urls={"themes": "/web/analytics"},
            group_counts={"themes": 0},
            sentiment=None,
            filter_return_to=None,
            groups=[],
        ),
    )
    assert "Группировка анализов" in analytics_html
    assert "data-services-panel" not in analytics_html
    assert "data-empty-services-layout" not in analytics_html


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_empty_services_panel_desktop_collapse_connect_and_mobile_drawer(theme):
    playwright_sync = pytest.importorskip("playwright.sync_api")
    env = _env(use_real_base=True)
    perms = NS(
        can_open_chat=True,
        can=lambda *a: True,
        can_manage_workspace=lambda *a: False,
        is_owner=True,
        workspace_role="OWNER",
    )
    meta = section_panel_meta("analytics")
    html = env.get_template("web/analytics.html").render(
        request=NS(url=NS(path="/web/analytics", query=""), query_params={}),
        user=NS(id=1, username="alice", role=None, has_admin_access=lambda: False),
        tenant=NS(id=7, name="Demo"),
        perms=perms,
        section="analytics",
        nav=[],
        mobile_nav=[],
        workspaces=[],
        flashes=[],
        csrf="tok",
        unread_notifications=0,
        pending_approvals_count=0,
        member_level=None,
        analytics=NS(
            kpis=NS(total_analyses=0, total_posts=0, peak_users=0, cost_usd=0.0),
            chains=[],
            sentiment_by_user=[],
            activity_by_user=[],
        ),
        grouped_data=NS(groups=[]),
        days="30",
        periods=[("30", "30 дней")],
        is_superuser=False,
        tenants=[],
        filter_tenant_id=None,
        chains_url="/web/analytics/chains",
        connector_states={"vk": "add", "telegram": "connected", "email": "add", "yandex_disk": "unavailable"},
        **meta,
    )

    with playwright_sync.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": 1440, "height": 900}, color_scheme=theme)

        def respond(route):
            path = urlsplit(route.request.url).path
            if path == "/web/analytics":
                return route.fulfill(content_type="text/html", body=html)
            if path == "/web/settings":
                plat = route.request.headers.get("x-source-connect", "vk")
                return route.fulfill(
                    content_type="text/html",
                    body=(
                        f'<section data-connector-platform="{plat}" data-service-state="connected">'
                        '<p class="source-connect-success">Подключено</p>'
                        '<template data-service-indicator><span class="source-service-state" data-service-state="connected">OK</span></template>'
                        "</section>"
                    ),
                )
            if path.startswith("/static/") and (ROOT / "app" / path[1:]).is_file():
                return route.fulfill(path=ROOT / "app" / path[1:])
            route.abort()

        page.route("**/*", respond)
        page.goto("https://app.invalid/web/analytics")
        assert page.locator("html").evaluate("el => el.style.colorScheme") == theme
        panel = page.locator("[data-services-panel]")
        playwright_sync.expect(panel).to_be_visible()
        playwright_sync.expect(panel.locator('[data-source-connect="vk"]')).to_be_visible()

        # Desktop collapse/expand toggle
        toggle = page.locator("[data-services-panel-toggle]")
        toggle.click()
        playwright_sync.expect(page.locator("[data-empty-services-layout]")).to_have_attribute(
            "data-panel-collapsed", "true"
        )
        toggle.click()
        playwright_sync.expect(toggle).to_have_attribute("aria-expanded", "true")

        # Clicking a service opens #source-connect-dialog and syncs status indicator
        panel.locator('[data-source-connect="vk"]').click()
        dialog = page.locator("#source-connect-dialog")
        playwright_sync.expect(dialog).to_be_visible()
        playwright_sync.expect(dialog.locator(".source-connect-success")).to_be_visible()
        playwright_sync.expect(panel.locator('[data-source-connect="vk"]')).to_have_count(0)
        page.keyboard.press("Escape")

        # Mobile viewport: right aside hides, mobile trigger opens drawer cleanly
        page.set_viewport_size({"width": 390, "height": 844})
        playwright_sync.expect(panel).to_be_hidden()
        launcher = page.locator("[data-empty-services-open]")
        page.evaluate("document.body.style.overflow = 'auto'")
        launcher.click()
        drawer = page.locator("[data-empty-services-dialog]")
        playwright_sync.expect(drawer).to_be_visible()
        playwright_sync.expect(launcher).to_have_attribute("aria-expanded", "true")
        assert page.evaluate("document.body.style.overflow") == "hidden"
        page.keyboard.press("Escape")
        playwright_sync.expect(drawer).to_be_hidden()
        playwright_sync.expect(launcher).to_be_focused()
        playwright_sync.expect(launcher).to_have_attribute("aria-expanded", "false")
        assert page.evaluate("document.body.style.overflow") == "auto"
        launcher.click()
        drawer.locator("[data-dialog-close]").click()
        playwright_sync.expect(launcher).to_be_focused()
        launcher.click()
        drawer.locator('[data-source-connect="email"]').click()
        playwright_sync.expect(drawer).to_be_hidden()
        playwright_sync.expect(dialog).to_be_visible()
        playwright_sync.expect(dialog.locator(".source-connect-success")).to_be_visible()
        assert page.evaluate("document.body.style.overflow") == "hidden"
        page.keyboard.press("Escape")
        playwright_sync.expect(launcher).to_be_hidden()
        playwright_sync.expect(panel).to_have_attribute("hidden", "")
        playwright_sync.expect(toggle).to_have_attribute("hidden", "")
        playwright_sync.expect(page.locator("#page-content")).to_be_focused()
        assert page.evaluate("document.body.style.overflow") == "auto"
        browser.close()


def test_documents_knowledge_cases_empty_declutter_and_localized_availability() -> None:
    sample_sources = [
        NS(source_type="document_version", label="Версии документов", status="available", reason="Готово."),
        NS(source_type="file_catalog", label="Файлы папок", status="disabled", reason="Отключено флагом."),
        NS(
            source_type="private_file_results",
            label="Приватные результаты",
            status="unavailable",
            reason="Не активировано.",
        ),
        NS(source_type="restricted", label="Закрытый источник", status="denied", reason="Нет прав."),
    ]
    for page_name in ("documents", "knowledge", "cases"):
        html = _render_empty_evidence_page(page_name, sample_sources)
        dom = BeautifulSoup(html, "html.parser")
        # Welcome card renders directly; secondary boundary filter & availability stay tucked inside closed disclosure
        disclosure = dom.select_one("details[data-empty-secondary-options]")
        assert disclosure is not None, f"{page_name} missing collapsed secondary options"
        assert not disclosure.has_attr("open"), f"{page_name} secondary options should be closed by default when empty"
        assert disclosure.select_one("[data-popover-select]") is not None
        assert disclosure.select_one('label[for="evidence-boundary-trigger"]') is not None
        assert html.index("data-evidence-empty") < html.index("data-empty-secondary-options")

        if page_name in ("documents", "knowledge"):
            assert "Сохранённые версии документов" not in html
            sources_box = disclosure.select_one("[data-p22-t92-sources]")
            assert sources_box is not None
            assert "облачная" in sources_box.get_text()
            assert "(граница: cloud)" not in html
            # Machine status attributes preserved; visible labels localized to Russian
            assert sources_box.select_one('[data-source-type="document_version"][data-source-status="available"]')
            assert sources_box.select_one('[data-source-type="file_catalog"][data-source-status="disabled"]')
            assert sources_box.select_one('[data-source-type="private_file_results"][data-source-status="unavailable"]')
            assert sources_box.select_one('[data-source-type="restricted"][data-source-status="denied"]')
            for ru_label in ("Доступно", "Отключено", "Недоступно", "Нет доступа"):
                assert ru_label in sources_box.get_text()
            for raw_en in (">available<", ">disabled<", ">unavailable<", ">denied<"):
                assert raw_en not in str(sources_box)
            # Availability items are borderless (no slate border utility classes)
            items = sources_box.select(".ui-source-availability-item")
            assert len(items) == 4
            for item in items:
                assert "border" not in (item.get("class") or [])


def test_unified_radius_and_control_height_rules_in_css() -> None:
    ui_css = (ROOT / "app/static/css/ui.css").read_text(encoding="utf-8")
    shell_css = (ROOT / "app/static/css/shell.css").read_text(encoding="utf-8")
    assert "--ui-radius-card: .75rem;" in ui_css
    assert "--ui-radius-control: .5rem;" in ui_css
    assert ".ui-control:not(textarea)" in ui_css
    assert "height: 38px;" in ui_css
    assert ".ui-inline-form-row" in ui_css
    assert ".ui-source-availability-item" in ui_css
    assert "border: 0;" in ui_css
    assert "min-height: 38px;" in shell_css


def _render_empty_evidence_page(page_name, sources=(), real_base=False):
    route = f"/web/{page_name}"
    meta = section_panel_meta(page_name)
    return (
        _env(real_base)
        .get_template(f"web/{page_name}.html")
        .render(
            request=NS(url=URL(route), query_params={}),
            path=route,
            user=NS(id=1, username="fixture", role=None, has_admin_access=lambda: False),
            tenant=NS(id=7, name="Fixture"),
            perms=NS(
                can_open_chat=True,
                can=lambda *a: True,
                can_manage_workspace=lambda *a: False,
                is_owner=True,
                workspace_role="OWNER",
            ),
            section=page_name,
            nav=[],
            mobile_nav=[],
            workspaces=[],
            flashes=[],
            csrf="fixture",
            unread_notifications=0,
            pending_approvals_count=0,
            member_level=None,
            boundary="cloud",
            evidence_rows=[],
            source_types=sources,
            entry_result=None,
            entry_error=None,
            capability_states=[],
            connector_states={"yandex_disk": "add"},
            **({"q": ""} if page_name == "knowledge" else {}),
            **meta,
        )
    )


@pytest.fixture
def evidence_browser():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))

        def open_page(page_name, theme):
            path = f"/web/{page_name}"
            html = _render_empty_evidence_page(page_name, real_base=True)
            page = browser.new_page(viewport={"width": 1440, "height": 900}, color_scheme=theme)

            def respond(route):
                target = urlsplit(route.request.url).path
                asset = ROOT / "app" / target.lstrip("/")
                if target == path:
                    return route.fulfill(content_type="text/html", body=html)
                if target.startswith("/static/") and asset.is_file():
                    return route.fulfill(path=asset)
                route.abort()

            page.route("**/*", respond)
            page.goto(f"https://app.invalid{path}")
            return page

        yield open_page, playwright.expect
        browser.close()


@pytest.mark.parametrize("page_name", ["documents", "knowledge"])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_empty_evidence_service_actions_open_shared_mobile_drawer(page_name, theme, evidence_browser):
    open_page, expect = evidence_browser
    page = open_page(page_name, theme)
    assert page.locator("html").evaluate("el => el.style.colorScheme") == theme
    launcher = page.locator("[data-empty-services-open]")
    panel = page.locator("[data-services-panel]")
    toggle = page.locator("[data-services-panel-toggle]")
    layout = page.locator("[data-empty-services-layout]")
    expect(launcher).to_be_hidden()
    expect(panel).to_be_visible()
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(layout).to_have_attribute("data-panel-collapsed", "true")
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")

    # Optional availability labels must not be announced if no sources were supplied.
    summary = page.locator("[data-empty-secondary-options] summary")
    expect(summary).to_have_text("Параметры области")
    page.set_viewport_size({"width": 390, "height": 844})
    expect(panel).to_be_hidden()
    expect(toggle).to_be_hidden()
    page.evaluate("document.body.style.overflow = 'auto'")
    launcher.click()
    drawer = page.locator("#empty-services-dialog")
    expect(drawer).to_be_visible(timeout=1500)
    assert drawer.evaluate("el => el.matches(':modal')")
    expect(launcher).to_have_attribute("aria-expanded", "true")
    assert page.evaluate("document.body.style.overflow") == "hidden"
    page.keyboard.press("Escape")
    expect(drawer).to_be_hidden()
    expect(launcher).to_be_focused()
    expect(launcher).to_have_attribute("aria-expanded", "false")
    assert page.evaluate("document.body.style.overflow") == "auto"


def test_evidence_inline_form_actions_have_matching_computed_heights(evidence_browser):
    open_page, _ = evidence_browser
    page = open_page("documents", "light")
    disclosure = page.locator("[data-empty-secondary-options]")
    disclosure.locator("summary").click()
    row = disclosure.locator(".ui-inline-form-row")

    # Native form controls are real; the anchor/button pair probes the same
    # documented inline component across HTML tags, without sending a form.
    row.evaluate(
        """el => {
        const link = document.createElement('a');
        link.href = '#'; link.className = 'ui-button'; link.textContent = 'Link';
        const button = document.createElement('button');
        button.type = 'button'; button.className = 'ui-button'; button.textContent = 'Button';
        el.append(link, button);
    }"""
    )
    controls = row.locator("[data-popover-trigger], button.ui-control, a.ui-button, button.ui-button")
    assert controls.evaluate_all("els => els.map(el => getComputedStyle(el).minHeight)") == ["38px"] * 4
    assert controls.evaluate_all("els => els.map(el => el.getBoundingClientRect().height)") == [38, 38, 38, 38]
    page.set_viewport_size({"width": 390, "height": 844})
    heights = controls.evaluate_all("els => els.map(el => el.getBoundingClientRect().height)")
    assert len(heights) == 4 and min(heights) >= 44
