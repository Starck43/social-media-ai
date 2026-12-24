"""Behavior of the shared mobile shell with synthetic workspace navigation."""

import os
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import urlsplit

import pytest
from jinja2 import Environment, FileSystemLoader

from tests.source_import_isolation import load_isolated_source

ROOT = Path(__file__).resolve().parents[2]
__source_only__ = True

nav = load_isolated_source(
    "_p22_t144_nav",
    ROOT / "app/web/nav.py",
    {"app.core.access_catalog": NS(resource_for=lambda key: NS(key=key, model_name=key))},
)

PAGES = {item.href: item.key for item in nav.NAV_ITEMS}
LABELS = ["Сегодня", "Задачи", "Чат", "Переписка"]


def _render(section, *, limited=False, embedded=False):
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    env.filters["ui_label"] = str
    env.globals.update(static_v=lambda path: "/static/" + path, url_for=lambda name, path: "/static/" + path)
    template = env.from_string(
        '{% extends "web/base.html" %}{% block page_heading %}Сегодня{% endblock %}'
        "{% block page_actions %}<button>Действие страницы</button>{% endblock %}"
    )
    perms = NS(
        is_owner=not limited,
        can_open_chat=not limited,
        can=lambda resource, action: not limited or (resource, action) == ("planner.task", "view"),
        can_manage_workspace=lambda _: False,
    )
    return template.render(
        user=NS(id=1, username="Test", role=None, has_admin_access=lambda: False),
        tenant=NS(id=1, name="Synthetic workspace"),
        perms=perms,
        nav=tuple(item for item in nav.NAV_ITEMS if nav.allows(item, perms)),
        mobile_nav=tuple(item for item in nav.MOBILE_NAV_ITEMS if nav.allows(item, perms)),
        request=NS(query_params={"embedded": "1"} if embedded else {}),
        section=section,
        csrf="synthetic",
        workspaces=[],
        flashes=[],
    )


def test_limited_shell_and_embedded_have_no_extra_nav():
    own = _render("dashboard", limited=True)
    mobile = own.split("data-work-mobile-nav>", 1)[1].split("</nav>", 1)[0]
    assert 'href="/web/tasks"' in mobile
    assert 'href="/web/chat"' not in mobile
    assert 'href="/web/communications"' not in mobile
    assert "Ещё" not in mobile
    embedded = _render("tasks", embedded=True)
    assert "data-work-mobile-nav" not in embedded
    assert 'data-dialog-open="navigation-drawer"' not in embedded


def _route(route):
    url = urlsplit(route.request.url)
    if url.hostname != "mobile-shell.test":
        body = "window.tailwind = {};" if url.hostname == "cdn.tailwindcss.com" else ""
        route.fulfill(status=200, content_type="application/javascript", body=body)
    elif url.path in PAGES:
        route.fulfill(
            status=200,
            content_type="text/html; charset=utf-8",
            body=_render(PAGES[url.path]),
        )
    elif url.path.startswith(("/static/css/", "/static/js/")):
        asset = ROOT / "app" / url.path.lstrip("/")
        if not asset.is_file():
            route.fulfill(status=404)
            return
        content_type = "text/css" if asset.suffix == ".css" else "application/javascript"
        route.fulfill(status=200, content_type=content_type, body=asset.read_text())
    else:
        route.fulfill(status=404)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_mobile_shell_rotates_and_keeps_the_drawer_accessible(theme):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        if not executable and not Path(runtime.chromium.executable_path).is_file():
            pytest.skip("Chromium is not installed")
        browser = runtime.chromium.launch(executable_path=executable)
        try:
            page = browser.new_page(
                viewport={"width": 390, "height": 844},
                color_scheme=theme,
                is_mobile=True,
                has_touch=True,
            )
            page.route("**/*", _route)
            page.goto("http://mobile-shell.test/web/")
            playwright.expect(page.locator("html")).to_have_attribute("data-theme-preference", "system")
            assert ("dark" in (page.locator("html").get_attribute("class") or "").split()) == (theme == "dark")
            burger = page.get_by_role("button", name="Открыть навигацию")
            bell = page.get_by_role("button", name="Уведомления")
            close = page.get_by_role("button", name="Закрыть навигацию")
            rail = page.get_by_role("navigation", name="Разделы работы")
            drawer = page.get_by_role("dialog", name="Навигация")
            button_bounds = burger.bounding_box()
            bell_bounds = bell.bounding_box()
            assert button_bounds["x"] > bell_bounds["x"]
            assert button_bounds["y"] == bell_bounds["y"]
            assert min(button_bounds["width"], button_bounds["height"]) >= 44
            assert rail.get_by_role("link").all_inner_texts() == LABELS
            assert rail.locator("[aria-current=page]").inner_text() == "Сегодня"
            portrait = rail.bounding_box()
            assert portrait["width"] == 390 and portrait["y"] + portrait["height"] == 844
            launch = page.locator(".chat-dock-launcher").bounding_box()
            assert launch["y"] + launch["height"] <= portrait["y"]

            burger.click()
            playwright.expect(burger).to_have_attribute("aria-expanded", "true")
            assert page.locator("body").evaluate("body => body.style.overflow") == "hidden"
            page.keyboard.press("Escape")
            playwright.expect(drawer).to_be_hidden()
            playwright.expect(burger).to_be_focused()
            playwright.expect(burger).to_have_attribute("aria-expanded", "false")
            assert page.locator("body").evaluate("body => body.style.overflow") == ""

            burger.click()
            playwright.expect(close).to_be_focused()
            # Settle the real opening animation before rotating an already-open
            # drawer. The fixture has no Tailwind reset, so a guessed left edge
            # would conflate content-box width with viewport anchoring.
            drawer.evaluate(
                """node => Promise.all(node.getAnimations()
                    .filter(animation => animation.animationName === 'shell-drawer-in')
                    .map(animation => animation.finished))"""
            )
            assert drawer.evaluate("node => node.getBoundingClientRect().right === innerWidth")
            page.set_viewport_size({"width": 844, "height": 390})
            playwright.expect(drawer).to_be_visible()
            playwright.expect(close).to_be_focused()
            alignment = drawer.evaluate(
                """node => {
                    const {left, right} = node.getBoundingClientRect();
                    return {
                        onRight: left > innerWidth / 2 && right === innerWidth,
                        reopening: node.getAnimations().some(animation => animation.playState === 'running'),
                    };
                }"""
            )
            assert alignment == {"onRight": True, "reopening": False}
            close.evaluate("(button) => button.click()")
            assert drawer.evaluate("node => node.open && node.hasAttribute('data-shell-closing')")
            playwright.expect(drawer).to_be_hidden()
            playwright.expect(burger).to_be_focused()
            landscape = rail.bounding_box()
            assert landscape["x"] + landscape["width"] == 844
            assert landscape["y"] == 0 and landscape["height"] == 390
            assert page.locator(".shell-layout").bounding_box()["width"] <= landscape["x"]
            launch = page.locator(".chat-dock-launcher").bounding_box()
            assert launch["x"] + launch["width"] <= landscape["x"]
            for link in rail.get_by_role("link").all():
                assert min(link.bounding_box()["width"], link.bounding_box()["height"]) >= 44

            page.emulate_media(reduced_motion="reduce")
            burger.click()
            assert drawer.evaluate("node => getComputedStyle(node).animationName") == "none"
            page.mouse.click(10, 130)
            playwright.expect(drawer).to_be_hidden()
            playwright.expect(burger).to_be_focused()
            rail.get_by_role("link", name="Задачи").click()
            assert page.url.endswith("/web/tasks")
            assert rail.locator("[aria-current=page]").inner_text() == "Задачи"

            burger.click()
            page.set_viewport_size({"width": 1440, "height": 900})
            playwright.expect(drawer).to_be_hidden()
            playwright.expect(burger).to_be_hidden()
            playwright.expect(rail).to_be_hidden()
            playwright.expect(page.locator(".shell-sidebar")).to_be_visible()
            assert page.locator("body").evaluate("body => body.style.overflow") == ""
        finally:
            browser.close()


@pytest.mark.parametrize("path,has_rail", [("/web/", True), ("/web/sources", False)])
def test_wide_touch_landscape_reserves_simulated_notch_insets(path, has_rail):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        if not executable and not Path(runtime.chromium.executable_path).is_file():
            pytest.skip("Chromium is not installed")
        browser = runtime.chromium.launch(executable_path=executable)
        try:
            page = browser.new_page(viewport={"width": 844, "height": 390}, is_mobile=True, has_touch=True)
            page.route("**/*", _route)
            page.goto("http://mobile-shell.test" + path)
            # Chromium's desktop-based emulation has no hardware notch. Replace
            # the CSS inputs with nonzero insets while exercising actual layout.
            page.add_style_tag(content=".ui-shell { --shell-safe-left: 58px; --shell-safe-right: 46px; }")
            assert page.locator(".shell-page-heading").bounding_box()["x"] >= 58
            burger = page.get_by_role("button", name="Открыть навигацию").bounding_box()
            rail = page.locator("[data-work-mobile-nav]")
            content = page.locator(".shell-content")
            assert content.evaluate("el => getComputedStyle(el).paddingLeft") == "58px"
            if has_rail:
                assert content.evaluate("el => getComputedStyle(el).paddingRight") == "16px"
                rail_box = rail.bounding_box()
                assert rail_box["width"] == 76 + 46
                assert rail.evaluate("el => getComputedStyle(el).paddingRight") == "46px"
                assert burger["x"] + burger["width"] < rail_box["x"]
                for link in rail.get_by_role("link").all():
                    box = link.bounding_box()
                    assert box["x"] + box["width"] <= 844 - 46
            else:
                assert rail.count() == 0
                assert content.evaluate("el => getComputedStyle(el).paddingRight") == "46px"
                assert burger["x"] + burger["width"] <= 844 - 46
            dock = page.locator(".chat-dock-launcher").bounding_box()
            assert dock["x"] + dock["width"] <= 844 - 46
        finally:
            browser.close()
