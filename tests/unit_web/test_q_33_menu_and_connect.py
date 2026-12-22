"""Workspace preferences and connect-only returns; no DB or provider transport."""

from types import SimpleNamespace as NS

import pytest
from playwright.sync_api import expect
from starlette.responses import RedirectResponse

from app.web.source_connect import vk_state
from app.web.workspace_preference import COOKIE, MAX_AGE, preferred_workspace, remember_workspace
from tests.unit_web.test_q_24_source_services import HOME, PANEL, page, serve  # noqa: F401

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
