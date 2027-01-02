"""Real Settings dialog and device grant store; native picker and network simulated."""

import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, environment, offline
from tests.unit_web.test_p23_t04_settings_entry import DEVICE, IDENTITY, URL, make_settings, render_fragment

__source_only__ = True

NATIVE = """
    window.nativeActions = [];
    window.nativeState = 'granted';
    window.nativeChoice = 'allow';
    window.showDirectoryPicker = async options => {
        window.nativeActions.push(['pick', options.mode]);
        if (options.mode !== 'read') throw new Error('Requested filesystem write');
        if (window.nativeChoice === 'cancel') throw new DOMException('Cancelled', 'AbortError');
        return (await navigator.storage.getDirectory()).getDirectoryHandle('AI Assistant', {create: true});
    };
    FileSystemHandle.prototype.queryPermission = async function(options) {
        window.nativeActions.push(['query', options.mode]);
        if (options.mode !== 'read') throw new Error('Queried filesystem write');
        return window.nativeState;
    };
    FileSystemHandle.prototype.requestPermission = async function(options) {
        window.nativeActions.push(['request', options.mode]);
        if (options.mode !== 'read') throw new Error('Requested filesystem write');
        return window.nativeState = window.nativeChoice === 'allow' ? 'granted' : 'denied';
    };
"""


def test_settings_has_no_personal_search_and_keeps_grant_scripts():
    env, ctx = environment(), make_settings()
    doc = BeautifulSoup(env.get_template("web/settings.html").render(**ctx), "html.parser")
    assert not doc.select_one("#browser-folder-dialog, #browser-folder-content")
    assert not doc.select('script[src*="browser-folder-panel.js"], script[src*="browser-folders.js"]')
    assert not doc.select('link[href*="browser-folders.css"]')
    assert len(doc.select('script[src*="folder-device-grants.js"]')) == 1
    local = BeautifulSoup(render_fragment(env, ctx, "local_gateway"), "html.parser")
    assert not local.select("[data-browser-folder]")
    assert "Поиск в личной папке" not in local.get_text()
    source = BeautifulSoup(render_fragment(env, ctx, "local_gateway", settings_dialog=False), "html.parser")
    assert not source.select("[data-browser-folder]")
    assert source.select_one('a[href="/web/settings?tab=connections#conn-ws-local_gateway"]')


@pytest.mark.parametrize("width,theme", [(390, "dark"), (1440, "light")])
def test_device_empty_add_menu_and_real_read_grants(width, theme):
    env, ctx = environment(), make_settings()
    html = offline(env.get_template("web/settings.html").render(**ctx)).replace(
        "http://fixture.test", "https://fixture.test"
    )
    calls, errors, dialogs = [], [], []

    def serve(route):
        request = route.request
        url = urlsplit(request.url)
        if url.hostname != "fixture.test":
            return route.abort()
        if url.path.startswith("/static/vendor/"):
            return route.fulfill(
                content_type="application/javascript",
                body="window.tailwind = {};" if url.path.endswith("tailwind.js") else "",
            )
        if url.path.startswith("/static/") and (ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / url.path[1:])
        if url.path == "/web/settings":
            if request.headers.get("x-source-connect"):
                assert request.headers["x-source-connect"] == "local_gateway"
                return route.fulfill(content_type="text/html", body=render_fragment(env, ctx, "local_gateway"))
            return route.fulfill(content_type="text/html", body=html)
        assert url.path == DEVICE and request.method == "GET", request.url
        calls.append(url.path)
        return route.fulfill(json=IDENTITY)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"), args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 880})
        page.set_default_timeout(5000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("dialog", lambda dialog: (dialogs.append(dialog.type), dialog.dismiss()))
        page.add_init_script(NATIVE)
        page.route("**/*", serve)
        page.goto(URL)
        page.evaluate("theme => window.AppTheme.setMode(theme)", theme)
        opener = page.locator("#conn-ws-local_gateway [data-source-connect]")
        opener.click()
        parent = page.locator("#source-connect-dialog")
        empty = parent.locator("[data-device-empty]")
        row = parent.locator("[data-device-list] .drive-node")
        expect(empty).to_be_visible()
        expect(empty.get_by_text("Папки и доступ")).to_be_visible()
        expect(parent.locator("[data-device-add]:visible")).to_have_count(1)
        assert page.locator("#browser-folder-dialog").count() == 0
        assert page.evaluate("window.nativeActions") == []
        screenshot_dir = os.environ.get("SETTINGS_TEST_SCREENSHOTS_DIR")
        if screenshot_dir and width == 390:
            page.screenshot(path=Path(screenshot_dir) / "local-folder-empty-390-dark.png")

        add = empty.get_by_role("button", name="Настроить папки")
        page.evaluate("window.nativeChoice = 'cancel'")
        add.click()
        expect(empty).to_be_visible()
        assert page.evaluate("FolderDeviceGrants.forScope(101, 7).list()") == []
        page.evaluate("window.nativeChoice = 'allow'; window.nativeState = 'denied'")
        add.click()
        expect(parent.locator("[data-device-status]")).to_contain_text("Не удалось")
        assert page.evaluate("FolderDeviceGrants.forScope(101, 7).list()") == []
        page.evaluate("window.nativeState = 'granted'")
        add.click()
        expect(empty).to_be_hidden()
        expect(row).to_have_count(1)
        expect(row.locator("bdi")).to_have_text("AI Assistant")
        expect(row.locator(".connector-current-access")).to_have_text("Только чтение")
        expect(parent.locator("[data-device-count]")).to_have_text("Рабочие папки · 1")
        assert row.locator("button:visible").count() == 1
        assert page.evaluate("nativeActions.filter(a => a[0] === 'request')") == []
        original = page.evaluate("FolderDeviceGrants.forScope(101, 7).list()")[0]
        if screenshot_dir and width == 390:
            page.screenshot(path=Path(screenshot_dir) / "local-folder-connected-390-dark.png")
        menu = row.locator("[data-popover-trigger]")
        menu.click()
        if screenshot_dir and width == 390:
            page.screenshot(path=Path(screenshot_dir) / "local-folder-menu-390-dark.png")
        row.locator("[data-device-action=revoke]").click()
        page.locator("[data-confirm-cancel]").click()
        expect(menu).to_be_focused()
        assert page.evaluate("FolderDeviceGrants.forScope(101, 7).list()") == [original]
        menu.click()
        row.locator("[data-device-action=revoke]").click()
        page.locator("[data-confirm-accept]").click()
        expect(row.locator(".connector-current-access")).to_have_text("Доступ отозван")
        revoked = page.evaluate("FolderDeviceGrants.forScope(101, 7).list()")[0]
        assert revoked["ref"] != original["ref"]
        assert (
            page.evaluate(
                "ref => FolderDeviceGrants.forScope(101, 7).readHandle(ref).then(() => false, e => e.name)",
                original["ref"],
            )
            == "NotFoundError"
        )
        menu.click()
        row.locator("[data-device-action=restore]").click()
        expect(row.locator(".connector-current-access")).to_have_text("Только чтение")
        restored = page.evaluate("FolderDeviceGrants.forScope(101, 7).list()")[0]
        assert restored["ref"] not in (original["ref"], revoked["ref"])
        # Browser still authorizes read; restoration was an application change only.
        assert page.evaluate("nativeActions.filter(a => a[0] === 'request')") == []
        page.evaluate("window.nativeState = 'prompt'; window.nativeChoice = 'deny'")
        parent.locator("[data-dialog-close]").click()
        opener.click()
        expect(row.locator(".connector-current-access")).to_have_text("Требуется разрешение")
        menu.click()
        row.locator("[data-device-action=restore]").click()
        expect(parent.locator("[data-device-status]")).to_contain_text("Не удалось")
        assert page.evaluate("nativeActions.filter(a => a[0] === 'request')") == [["request", "read"]]
        still = page.evaluate("FolderDeviceGrants.forScope(101, 7).list()")[0]
        assert still["ref"] == restored["ref"] and still["status"] == "permission-required"
        page.evaluate("window.nativeChoice = 'allow'")
        menu.click()
        row.locator("[data-device-action=restore]").click()
        expect(row.locator(".connector-current-access")).to_have_text("Только чтение")
        assert page.evaluate("nativeActions.filter(a => a[0] === 'request')") == [["request", "read"]] * 2
        assert page.evaluate("nativeActions.every(a => a[1] === 'read')")
        assert parent.evaluate("d => d.scrollWidth <= d.clientWidth + 1")
        assert calls and not errors and not dialogs
        browser.close()
