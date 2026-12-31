"""Workspace preferences and connect-only returns; no DB or provider transport."""

from types import SimpleNamespace as NS
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect
from starlette.responses import RedirectResponse

from app.web.source_connect import vk_state
from app.web.workspace_preference import COOKIE, MAX_AGE, preferred_workspace, remember_workspace
from tests.unit_web.test_p22_t41_task_edit_ux import _common_ctx, _templates
from tests.unit_web.test_p22_t110_source_connections import card
from tests.unit_web.test_q_24_source_services import HOME, PANEL, ROOT, page, serve  # noqa: F401

__source_only__ = True


def test_workspace_preference_is_account_bound_and_revalidated():
    request = NS(session={}, cookies={}, url=NS(scheme="https"))
    response = remember_workspace(request, RedirectResponse("/"), user_id=10, tenant_id=20)
    assert request.session["app_tenant_id"] == 20
    cookie = response.headers["set-cookie"]
    for part in ("HttpOnly", "SameSite=lax", "Secure", f"Max-Age={MAX_AGE}"):
        assert part in cookie
    request.cookies[COOKIE] = response.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
    request.cookies[COOKIE] = request.cookies[COOKIE].strip('"')
    request.session.clear()
    assert preferred_workspace(request, 10, [30, 20]) == 20
    assert preferred_workspace(request, 11, [30, 20]) == 30
    assert preferred_workspace(request, 10, [30]) == 30
    assert preferred_workspace(request, 10, []) is None
    request.session["app_tenant_id"] = 30
    assert preferred_workspace(request, 10, [30, 20]) == 30


@pytest.mark.parametrize(
    ("state", "can_connect", "manual_token", "expected"),
    [
        ("unconfigured", False, False, "unavailable"),
        ("missing", False, False, "unavailable"),
        ("missing", True, False, "add"),
        ("reauth", True, False, "renew"),
        ("connected", False, True, "saved"),
    ],
)
def test_vk_launch_requires_usable_configuration(state, can_connect, manual_token, expected):
    status = NS(state=state, can_connect=can_connect, manual_token=manual_token)
    assert vk_state(status) == expected


@pytest.mark.parametrize("width", [390, 1440])
def test_verified_vk_return_without_a_launcher_opens_once(page, width):  # noqa: F811
    page.set_viewport_size({"width": width, "height": 850})
    requests = serve(page, [], vk_state="connected")
    page.goto(HOME + "?return=1#connect-vk")
    expect(page.locator(PANEL + ' [data-source-connect="vk"]')).to_have_count(0)
    dialog = page.locator("#source-connect-dialog")
    expect(dialog).to_have_count(1)
    expect(dialog.locator(".source-connect-success")).to_be_visible()
    expect(page).to_have_url(HOME + "?return=1")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    page.reload()
    expect(dialog).to_be_hidden()
    assert requests == ["catalog", "vk", "catalog"]


@pytest.mark.parametrize("count,expected_inline", [(1, True), (3, True), (4, False)])
def test_account_menu_expands_only_small_workspace_lists(count, expected_inline):
    ctx = _common_ctx()
    ctx["workspaces"] = [
        NS(tenant=NS(id=i, name=f"Workspace {i}"), active=i == 1, role="member") for i in range(1, count + 1)
    ]
    markup = _templates().get_template("web/_shell_nav.html").render(**ctx, menu_id="desktop")
    soup = BeautifulSoup(markup, "html.parser")
    if expected_inline:
        assert soup.select("section.shell-workspaces-inline")
        assert not soup.select("details.shell-workspace-switcher")
    else:
        menus = soup.select("details.shell-workspace-switcher")
        assert menus and all(not menu.has_attr("open") for menu in menus)


def _editor_markup(embedded, **context_overrides):
    ctx = _common_ctx()
    ctx["request"] = NS(
        query_params={"embedded": "1"} if embedded else {}, state=NS(tenant_id=1, web_user=NS(id=8))
    )
    ctx.update(context_overrides)
    return (
        _templates()
        .get_template("web/task_quick_create.html")
        .render(
            **ctx,
            embedded_editor=embedded,
            form_values={},
            automation={
                "platforms": {"vk": "ВКонтакте", "telegram": "Telegram"},
                "sources": [],
                "scenarios": [],
                "can_digest": False,
                "can_create_scenario": False,
            },
            selected_sources=set(),
            context=None,
            members=[{"id": 8, "username": "starck"}],
            current_actor_id=8,
            can_assist=True,
            timezone_name="Europe/Moscow",
            origin=None,
            origin_id=None,
            boundary="cloud",
            thread_id=None,
        )
    )


@pytest.mark.parametrize("embedded", [False, True])
def test_task_editor_reuses_one_shared_source_dialog(embedded):
    soup = BeautifulSoup(_editor_markup(embedded), "html.parser")
    assert len(soup.select("#source-connect-dialog")) == 1
    assert len(soup.select('script[src$="/source-connect.js"]')) == 1
    for platform in ("vk", "telegram", "email"):
        selector = f'button[type="button"][data-dialog-open="source-connect-dialog"][data-source-connect="{platform}"]'
        assert soup.select_one(selector)
    assert soup.select_one('a[href^="/connections/vk/authorize"]') is None
    assert soup.select_one('a[href="/web/settings/telegram-accounts/workspace"]') is None


@pytest.mark.parametrize("embedded", [False, True])
def test_task_editor_vk_result_and_cancel_preserve_the_draft(page, embedded):  # noqa: F811
    editor = "/web/tasks/new"
    wrapper = "/q33-test"
    markup = _editor_markup(embedded)
    reads, posts = [], []

    def respond(route):
        request = route.request
        target = urlsplit(request.url)
        if target.netloc != "app.invalid":
            return route.abort()
        if request.method != "GET":
            posts.append(target.path)
            return route.abort()
        if target.path == wrapper:
            return route.fulfill(content_type="text/html", body=f'<iframe src="{editor}?embedded=1"></iframe>')
        if target.path == editor:
            return route.fulfill(content_type="text/html", body=markup)
        if target.path == "/web/settings" and request.headers.get("x-source-connect") == "vk":
            reads.append(target.query)
            state = "connected" if len(reads) == 3 else "renew"
            return route.fulfill(content_type="text/html", body=card("vk", state))
        asset = ROOT / "app" / target.path[1:]
        if target.path.startswith("/static/") and asset.is_file():
            return route.fulfill(path=asset)
        return route.abort()

    page.route("**/*", respond)
    page.set_viewport_size({"width": 1440, "height": 1000})
    url = "https://app.invalid" + (wrapper if embedded else editor)
    page.goto(url)
    surface = page.frame_locator("iframe") if embedded else page
    title = surface.locator("#create-title")
    title.fill("Unsaved Q-33 draft")
    surface.get_by_role("button", name="Мастер настройки", exact=True).click()
    surface.locator('input[name="task_type"][value="social"]').check()
    surface.locator('[data-task-step="type"] [data-task-next]').click()
    launch = surface.locator('[data-task-step="platform"] [data-source-connect="vk"]')
    launch.click()
    dialog = surface.locator("#source-connect-dialog")
    initial = dialog.locator("[data-vk-connect]")
    expect(initial).to_be_visible()
    # Stub only the provider boundary; the shared dialog still verifies the authenticated card.
    dialog.evaluate(
        """() => {
            let attempt = 0;
            window.authorizeSourceVK = async (_url, _anchor, status) => {
                if (++attempt === 1) {
                    status.textContent = 'Вход отменён. Можно попробовать ещё раз.';
                    return false;
                }
                return true;
            };
        }"""
    )
    initial.click()
    expect(dialog.get_by_role("alert")).to_contain_text("Вход отменён")
    initial.click()
    expect(dialog.locator(".source-connect-success")).to_be_visible()
    dialog.locator("[data-dialog-close]").click()
    expect(dialog).to_be_hidden()
    expect(title).to_have_value("Unsaved Q-33 draft")
    expect(page).to_have_url(url)
    assert not posts
    assert reads == ["tab=connections"] * 3
