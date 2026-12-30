"""Source catalog and connector return. Synthetic catalog and provider responses."""

import os
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from app.services.social.connections import source_connection_spec
from app.web.source_catalog import source_service_specs
from tests.unit_web.test_p22_t48_source_management import ROOT, Perms, _connection, _source, _table_context
from tests.unit_web.test_p22_t103_source_detail import render
from tests.unit_web.test_p22_t110_source_connections import card

__source_only__ = True
HOME = "https://app.invalid/web/sources"
PANEL = "[data-sources-connect-panel]"


def catalog(sources, *, readonly=False, email_state="connected", vk_state="renew"):
    statuses = {
        item.id: _connection(platform=spec.platform)
        for item in sources
        if (spec := source_connection_spec(item)) is not None
    }
    return render(
        "sources",
        **_table_context(
            sources=sources,
            source_connections=statuses,
            connectors=source_service_specs(),
            connector_states={"vk": vk_state, "email": email_state, "telegram": "unavailable", "yandex_disk": "add"},
            resources=[dict(title="Письма", platform="email", kind="Почта", path="INBOX")] if not readonly else [],
            perms=Perms(not readonly),
        ),
    )


@pytest.fixture
def page():
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.set_default_timeout(3500)
        yield page
        browser.close()


def serve(page, sources, *, readonly=False, vk_state="renew"):
    requests = []

    def respond(route):
        path = urlsplit(route.request.url).path
        if path == "/web/sources":
            requests.append("catalog")
            return route.fulfill(content_type="text/html", body=catalog(sources, readonly=readonly, vk_state=vk_state))
        if path == "/web/sources/7/dialog":
            return route.fulfill(content_type="text/html", body=detail(sources[0]))
        if path == "/web/settings":
            service = route.request.headers["x-source-connect"]
            requests.append(service)
            return route.fulfill(content_type="text/html", body=card(service, "connected"))
        if path.startswith("/static/") and (ROOT / "app" / path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / path[1:])
        route.abort()

    page.route("**/*", respond)
    return requests


def detail(source):
    return render("_source_detail_body", source=source, dialog_view=True, owner_connection=_connection())


@pytest.mark.parametrize("width,theme", [(1440, "light"), (390, "dark")])
def test_filtered_catalog_never_opens_the_removed_service_panel(page, width, theme):
    page.set_viewport_size({"width": width, "height": 850})
    sources = [
        _source(1, "Стена"),
        _source(2, "Лента", params={"mode": "auto"}, owner_task_id=34),
        _source(3, "Архив", "telegram", is_active=False),
        _source(4, "Бот", "telegram", params={"mode": "api"}),
    ]
    serve(page, sources)
    page.goto(HOME)
    page.evaluate("theme => window.AppTheme.setMode(theme)", theme)
    page.locator('[data-source-filter="disabled"]').click()
    expect(page.locator("[data-source-row]:visible")).to_have_count(1)
    expect(page.locator(PANEL)).to_have_count(0)
    expect(page.locator(".source-connect-trigger")).to_have_count(0)
    expect(page.locator("[data-source-search]")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("empty", [True, False])
def test_empty_or_disabled_never_promotes_unrelated_accounts(page, empty):
    serve(page, [] if empty else [_source(7, "Архив", is_active=False)], readonly=True)
    page.goto(HOME)
    expect(page.locator(PANEL)).to_have_count(0)
    expect(page.locator('[href="/web/sources/new"]')).to_have_count(0)
    if empty:
        expect(page.locator("[data-sources-empty-card]")).to_be_visible()
        expect(page.locator("[data-source-search]")).to_have_count(0)
    else:
        expect(page.locator("[data-source-search]")).to_be_visible()


def test_verified_callback_does_not_require_a_catalog_launcher(page):
    requests = serve(page, [])
    page.goto(HOME + "#connect")
    expect(page.locator(PANEL)).to_have_count(0)
    page.goto(HOME + "?return=1#connect-vk")
    expect(page.locator("#source-connect-dialog .source-connect-success")).to_be_visible()
    assert requests == ["catalog", "catalog", "vk"]


def test_last_source_switch_uses_saved_state_and_keeps_filters(page):
    sources = [_source(7, "Стена"), _source(8, "Новости", "telegram", params={"mode": "user"})]
    requests = serve(page, sources)
    page.goto(HOME)
    page.locator("[data-source-search]").fill("Стена")
    dialog = page.locator("#source-detail-dialog")
    page.locator(".sources-table-name:visible").click()
    expect(dialog).to_be_visible()
    dialog.locator('input[type="checkbox"][name="is_active"]').evaluate("el => el.checked = false")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(page.locator(PANEL)).to_have_count(0)
    assert requests == ["catalog"]
    page.locator(".sources-table-name:visible").click()
    expect(dialog).to_be_visible()
    # HTMX swaps the saved server fragment. Only the returned state is authoritative.
    sources[0].is_active = False
    dialog.locator("#source-detail-body").evaluate("(el, saved) => el.outerHTML = saved", detail(sources[0]))
    page.keyboard.press("Escape")
    expect(page.locator(PANEL)).to_have_count(0)
    expect(page.locator("[data-source-catalog] [data-source-connect]")).to_have_count(0)
    expect(page.locator("[data-source-search]")).to_have_value("Стена")
    page.locator('[data-source-filter="disabled"]').click()
    expect(page.locator("[data-source-row]:visible")).to_have_count(1)
    expect(page.locator("[data-source-row]:visible")).to_contain_text("Стена")
    page.locator('[data-source-filter="connected"]').click()
    page.locator("[data-source-search]").fill("")
    expect(page.locator('[data-source-row="connected"]:visible')).to_contain_text("Письма")
    assert requests == ["catalog", "catalog"]


@pytest.mark.parametrize("width,theme", [(1440, "dark"), (1440, "light"), (390, "dark")])
def test_sources_header_unified_filters_and_responsive_sandbox_sidebar(page, width, theme):
    page.set_viewport_size({"width": width, "height": 850})
    sources = [_source(7, "Анна Стрижова"), _source(8, "Новости", "telegram", params={"mode": "user"})]

    def respond(route):
        path = urlsplit(route.request.url).path
        if path == "/web/sources":
            return route.fulfill(content_type="text/html", body=catalog(sources))
        if path == "/web/tasks/discovery/sandbox":
            return route.fulfill(
                content_type="text/html",
                body=(
                    '<!doctype html><html lang="ru"><body data-shell-section="tasks" data-embedded="1">'
                    "<section data-vk-sandbox><p>Форма проверки поиска</p></section></body></html>"
                ),
            )
        if path.startswith("/static/") and (ROOT / "app" / path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / path[1:])
        route.abort()

    page.route("**/*", respond)
    page.goto(HOME)
    page.evaluate("theme => window.AppTheme.setMode(theme)", theme)

    # Compact transparent "+ Новый" button beside "Источники", no header border/background.
    new_btn = page.locator("header.shell-page-heading #page-actions a.source-hub-new-btn")
    expect(new_btn).to_be_visible()
    expect(new_btn).to_have_text("Новый")
    expect(new_btn).to_have_attribute("aria-label", "Создать источник")
    header_metrics = page.evaluate(
        """() => {
            const hdr = document.querySelector('header.shell-page-heading');
            const h1 = document.querySelector('#page-heading');
            const btn = document.querySelector('a.source-hub-new-btn');
            return {
                hdrBg: getComputedStyle(hdr).backgroundColor,
                hdrBorderBottom: getComputedStyle(hdr).borderBottomWidth,
                btnBg: getComputedStyle(btn).backgroundColor,
                gap: Math.round(btn.getBoundingClientRect().left - h1.getBoundingClientRect().right),
                sameRow: Math.abs(
                    (h1.getBoundingClientRect().top + h1.getBoundingClientRect().height / 2) -
                    (btn.getBoundingClientRect().top + btn.getBoundingClientRect().height / 2)
                ) <= 4,
            };
        }"""
    )
    assert header_metrics["hdrBg"] == "rgba(0, 0, 0, 0)"
    assert header_metrics["hdrBorderBottom"] == "0px"
    assert header_metrics["btnBg"] == "rgba(0, 0, 0, 0)"
    assert 0 <= header_metrics["gap"] <= 14
    assert header_metrics["sameRow"] is True

    # Unified filter + search card.
    filter_card = page.locator("[data-source-filters]")
    expect(filter_card.locator("[data-source-search]")).to_be_visible()
    expect(filter_card.locator('[data-source-filter="all"]')).to_be_visible()

    # "Проверить поиск" button in "Источники социальных сетей" heading row (not page header).
    expect(page.locator("header.shell-page-heading [data-source-sandbox]")).to_have_count(0)
    toggle = page.locator(".source-section-head [data-source-sandbox-toggle]")
    expect(toggle).to_be_visible()
    expect(toggle).to_have_text("Проверить поиск")
    toggle.click()

    panel = page.locator("[data-source-sandbox-panel]")
    expect(panel).to_be_visible()
    is_modal = page.locator("#source-sandbox-layer").evaluate("d => d.matches(':modal')")
    assert is_modal == (width < 1024)
    dock_icon = panel.locator("[data-source-sandbox-close] .ui-sidebar-close-dock")
    modal_icon = panel.locator("[data-source-sandbox-close] .ui-sidebar-close-modal")
    if is_modal:
        expect(modal_icon).to_be_visible()
        expect(dock_icon).to_be_hidden()
    else:
        expect(dock_icon).to_be_visible()
        expect(modal_icon).to_be_hidden()
    expect(page.frame_locator("[data-source-sandbox-frame]").locator("[data-vk-sandbox]")).to_be_visible()

    panel.locator("[data-source-sandbox-close]").click()
    expect(panel).to_be_hidden()
    expect(toggle).to_be_focused()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
