"""DB-exempt unit and browser checks for left-menu empty welcome cards and right services sidebars."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import urlsplit

import pytest
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, StrictUndefined, select_autoescape

from app.services.social.connections import CONNECTIONS_BY_PLATFORM
from app.web.section_services import INTERACTIVE_PLATFORMS, SECTION_SERVICE_PROFILES, section_panel_meta, services_for_section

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
            "tasks",
            "web/task_hub.html",
            {
                "request": base_req,
                "user": base_user,
                "tenant": base_tenant,
                "perms": perms,
                "section": "tasks",
                "page": {"items": [], "scope": "mine", "status_filter": "open", "priority_filter": "", "can_team": True, "next_before_id": None},
                "active_filters": [],
                "boundary": "cloud",
                "decisions": [],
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
                "connector_states": {"telegram": "connected"},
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

    for section_key, tpl_name, ctx, marker in cases:
        html = env.get_template(tpl_name).render(**ctx)
        assert marker in html, f"{section_key} missing {marker}"
        assert "data-empty-services-layout" in html, f"{section_key} missing layout wrapper"
        assert "data-services-panel" in html, f"{section_key} missing right services panel"
        assert "data-services-panel-toggle" in html, f"{section_key} missing header toggle"
        assert "ui-empty-card--welcome" in html, f"{section_key} missing welcome card styling"
        assert "ui-welcome-steps" in html, f"{section_key} missing 3-step welcome strip"
        assert 'data-dialog-open="source-connect-dialog"' in html, f"{section_key} missing connect dialog buttons"
        assert "data-empty-services-dialog" in html, f"{section_key} missing mobile services drawer"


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


def test_empty_services_panel_desktop_collapse_connect_and_mobile_drawer():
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
        connector_states={"vk": "add", "telegram": "connected"},
        **meta,
    )

    with playwright_sync.sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})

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
                        '</section>'
                    ),
                )
            if path.startswith("/static/") and (ROOT / "app" / path[1:]).is_file():
                return route.fulfill(path=ROOT / "app" / path[1:])
            route.abort()

        page.route("**/*", respond)
        page.goto("https://app.invalid/web/analytics")
        panel = page.locator("[data-services-panel]")
        playwright_sync.expect(panel).to_be_visible()
        playwright_sync.expect(panel.locator('[data-source-connect="vk"]')).to_be_visible()

        # Desktop collapse/expand toggle
        toggle = page.locator("[data-services-panel-toggle]")
        toggle.click()
        playwright_sync.expect(page.locator("[data-empty-services-layout]")).to_have_attribute("data-panel-collapsed", "true")
        toggle.click()
        playwright_sync.expect(toggle).to_have_attribute("aria-expanded", "true")

        # Clicking a service opens #source-connect-dialog and syncs status indicator
        panel.locator('[data-source-connect="vk"]').click()
        dialog = page.locator("#source-connect-dialog")
        playwright_sync.expect(dialog).to_be_visible()
        playwright_sync.expect(dialog.locator(".source-connect-success")).to_be_visible()
        playwright_sync.expect(panel.locator('[data-source-connect="vk"] [data-service-state="connected"]')).to_be_visible()
        page.keyboard.press("Escape")

        # Mobile viewport: right aside hides, mobile trigger opens drawer cleanly
        page.set_viewport_size({"width": 390, "height": 844})
        playwright_sync.expect(panel).to_be_hidden()
        page.locator("[data-empty-services-open]").click()
        drawer = page.locator("[data-empty-services-dialog]")
        playwright_sync.expect(drawer).to_be_visible()
        drawer.locator('[data-source-connect="email"]').click()
        playwright_sync.expect(drawer).to_be_hidden()
        playwright_sync.expect(dialog).to_be_visible()
        browser.close()
