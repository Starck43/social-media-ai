"""Chromium with real standalone templates, synthetic listings and intercepted HTTP."""

import json
import os
from types import SimpleNamespace as NS
from urllib.parse import parse_qsl, urlsplit

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, environment

__source_only__ = True
ORIGIN = "http://fixture.test"
PICK = "/web/settings/cloud-folders/pick"
BROWSE = "/web/settings/yandex-connections/7/browse"
ACCESS = "/web/settings/yandex-connections/7/access"
CSP = "default-src 'none'; style-src 'self'; script-src 'nonce-cHJpdmF0ZQ=='; form-action 'self'"
NAME = 'Проект & <img src=x> "А"'


def picker(folder="/", choices=(), provider="yandex_disk", *, write=False):
    items = [NS(name=NAME, path="disk:/" + NAME), NS(name="Архив", path="disk:/Архив")]
    return (
        environment()
        .get_template("web/cloud_folder_picker.html")
        .render(
            provider=provider,
            disk_write_configured=write,
            folder=folder,
            parent=None if folder == "/" else "/",
            can_confirm=folder != "/" or provider == "mailru_cloud",
            items=items if folder == "/" else [NS(name="Внутри", path="disk:/Архив/Внутри")],
            handle="pending",
            csrf="token",
            choices=choices,
            next_offset=None,
            offset=0,
            cloud_nonce="cHJpdmF0ZQ==",
        )
    )


def browse(provider="yandex_disk", *, write=False):
    return (
        environment()
        .get_template("web/yandex_file_browser.html")
        .render(
            provider=provider,
            disk_write_configured=write,
            csrf="token",
            error=None,
            connection_id=7,
            parent="disk:/root",
            page=NS(
                root_path="disk:/root",
                current_path="disk:/root/nested",
                items=[NS(name=NAME, kind="file")],
                next_offset=100,
                truncated=False,
            ),
            previous_offset=None,
            root_access="read",
            policy_revision="revision",
            cloud_nonce="cHJpdmF0ZQ==",
        )
    )


def test_mailru_retains_single_folder_flow_and_read_only_browse():
    pick = BeautifulSoup(picker(provider="mailru_cloud"), "html.parser")
    view = BeautifulSoup(browse(provider="mailru_cloud"), "html.parser")
    for doc in (pick, view):
        assert not doc.select("[data-popover-select], [data-folder], [name=choices], [name=access], img, script[src]")
        assert "Облако Mail.ru" in doc.get_text()
    assert pick.select_one('button[value=confirm]').find_parent("form").select_one("[name=folder]")["value"] == "/"
    assert {form["action"] for form in view.select("form")} == {"/web/settings/mailru-cloud-connections/7/browse"}


@pytest.mark.parametrize("width,theme", [(360, "dark"), (1280, "light")])
def test_selection_navigation_and_root_scope(width, theme):
    posts, errors = [], []

    def serve(route):
        request = route.request
        url = urlsplit(request.url)
        if url.path.startswith("/static/css/"):
            return route.fulfill(path=ROOT / "app" / url.path[1:])
        if request.url not in {ORIGIN + path for path in (PICK, BROWSE, ACCESS)}:
            errors.append(url.path)
            return route.abort()
        if request.method == "POST":
            pairs = parse_qsl(request.post_data, keep_blank_values=True)
            fields = dict(pairs)
            assert len(fields) == len(pairs)
            posts.append((url.path, fields))
            if fields.get("action") == "list":
                html = picker(fields["folder"].removeprefix("disk:"), json.loads(fields["choices"]))
            else:
                html = browse()
        else:
            html = picker()
        return route.fulfill(content_type="text/html", body=html, headers={"Content-Security-Policy": CSP})

    with sync_playwright() as runtime, runtime.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN")) as browser:
        page = browser.new_page(viewport={"width": width, "height": 780}, color_scheme=theme)
        page.set_default_timeout(4000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", serve)
        page.goto(ORIGIN + PICK)
        assert page.evaluate("document.documentElement.classList.contains('dark')") == (theme == "dark")
        mark = page.locator(".cloud-mark").first
        for checked in (False, True):
            if checked:
                mark.click()
            assert mark.locator("input").is_checked() == checked
            expect(mark).to_have_css("border-top-width", "0px")
            expect(mark).to_have_css("background-color", "rgba(0, 0, 0, 0)")
            expect(mark.locator(".sc-choice-circle")).to_be_visible()
            expect(mark.locator(".sc-choice-circle")).to_have_css("width", "16px" if width == 360 else "20px")
            assert mark.bounding_box()["height"] >= (44 if width == 360 else 38)
        expect(page.locator('[value="confirm"]:visible')).to_have_count(0)
        trigger = page.get_by_role("button", name="Права папки " + NAME)
        trigger.click()
        page.keyboard.press("Escape")
        expect(trigger).to_be_focused()
        trigger.click()
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        expect(page.locator("[data-folder-access]").first).to_have_text("Чтение")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.get_by_role("button", name="Открыть папку Архив", exact=True).click()
        expect(page.locator(".cloud-pick-location strong")).to_have_text("Архив")
        first = {"path": "/" + NAME, "access": "read"}
        assert posts[-1][0] == PICK and json.loads(posts[-1][1]["choices"]) == [first]
        expect(page.get_by_role("button", name="Доступ к папке /" + NAME)).to_have_text("Чтение")
        page.locator("[data-cloud-picker-row] .cloud-mark").first.click()
        expect(page.locator('[data-folder="/Архив/Внутри"]')).to_be_disabled()
        page.get_by_role("button", name="На уровень выше").click()
        expect(page.locator("[data-folder]:checked")).to_have_count(2)
        assert page.locator("img, script[src]").count() == 0
        page.locator('[data-folder="/Архив"]').uncheck()
        expect(page.locator("[data-folder]:checked")).to_have_count(1)
        page.locator(".cloud-mark").last.click()
        page.get_by_role("button", name="Подключить", exact=True).click()
        expect(page.locator("[name=revision]")).to_have_value("revision")
        path, fields = posts[-1]
        assert path == PICK and json.loads(fields.pop("choices")) == [first, {"path": "/Архив", "access": "list"}]
        assert fields == {"_csrf": "token", "handle": "pending", "folder": "/", "offset": "0", "action": "save"}
        save = page.get_by_role("button", name="Сохранить")
        expect(save).to_be_disabled()
        page.get_by_role("button", name="Доступ к папке disk:/root").click()
        page.get_by_role("option", name="Только названия").click()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        save.click()
        expect(save).to_be_disabled()
        assert posts[-1] == (ACCESS, {"_csrf": "token", "revision": "revision", "access": "list"})
        assert page.evaluate("!localStorage.length && !sessionStorage.length")
        page.evaluate("localStorage.setItem('theme', 'light')")
        page.goto(ORIGIN + PICK)
        assert not page.evaluate("document.documentElement.classList.contains('dark')")
        assert not errors
