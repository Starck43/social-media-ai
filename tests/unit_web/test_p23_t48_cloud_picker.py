"""Exercise the actual Settings folder picker with offline provider-shaped responses only."""

import os
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, context, environment, offline

__source_only__ = True


@pytest.mark.parametrize("width,theme", [(320, "dark"), (390, "dark"), (1280, "light")])
def test_google_picker_selection_access_failure_and_reopen(width, theme):
    env, ctx = environment(), context("connections")
    card = dict(
        platform="google_drive",
        title="Google Диск",
        purpose="Рабочие папки",
        status=None,
        plan_allowed=True,
        is_oauth=True,
        rows=[],
        manual_kinds=[],
        drive_state="connected",
        drive_folders=[],
        drive_connected=True,
        drive_user=101,
        drive_workspace=7,
        drive_csrf="fixture",
        drive_grant_access="read",
        drive_create_limit=8192,
        drive_revision="v0",
        management_only=False,
    )
    ctx.update(
        connections=[card],
        request=SimpleNamespace(query_params={}, state=SimpleNamespace(tenant_id=7, web_user=SimpleNamespace(id=101))),
        workspace_connection_write=True,
    )
    folder = {"id": "long", "name": "Очень длинное название папки " * 5}
    nested = {"id": "child", "name": "Вложенные документы"}
    calls, errors = [], []
    deny = True

    def respond(route):
        request = route.request
        url = urlsplit(request.url)
        if url.hostname != "fixture.test":
            errors.append(url.hostname)
            return route.abort()
        if url.path.startswith("/static/"):
            asset = ROOT / "app" / url.path[1:]
            return route.fulfill(path=asset) if asset.is_file() else route.fulfill(status=404)
        if url.path == "/web/settings":
            if request.headers.get("x-source-connect"):
                html = env.get_template("web/_source_connect_card.html").render(
                    **ctx, card=card, source_connect="google_drive", service_state="connected", settings_dialog=True
                )
            else:
                html = offline(env.get_template("web/settings.html").render(**ctx))
            return route.fulfill(
                content_type="text/html", body=html.replace("http://fixture.test", "https://fixture.test")
            )
        assert request.method == "POST" and url.path.startswith("/web/settings/oauth/google_drive/")
        fields = parse_qs(request.post_data)
        assert (fields.pop("_csrf"), fields.pop("actor_id"), fields.pop("tenant_id")) == (["fixture"], ["101"], ["7"])
        assert fields.pop("revision") == [card["drive_revision"]]
        action = url.path.rsplit("/", 1)[1]
        calls.append(action)
        if action == "browse":
            assert fields in ({}, {"parent_id": ["long"]})
            names = [nested] if fields else [folder, {"id": "other", "name": "Проекты"}]
            if width == 320 and not fields:
                names.extend({"id": f"folder-{i}", "name": f"Папка {i}"} for i in range(40))
            return route.fulfill(json={"folders": names, "next_page_token": ""})
        assert fields.pop("folder_id") == ["long"]  # No root or foreign object may be submitted.
        if action == "select":
            assert not fields
            card["drive_folders"] = [dict(folder, access="list", path=[folder])]
        elif action == "access":
            assert fields == {"access": ["read"]}
            if deny:
                return route.fulfill(
                    status=403, json={"error": {"code": "drive_access_denied", "message": "Отказано."}}
                )
            card["drive_folders"][0]["access"] = "read"
        elif action == "remove":
            assert not fields
            card["drive_folders"] = []
        else:
            raise AssertionError(action)
        card["drive_revision"] = f"v{len(calls)}"
        return route.fulfill(json={"selected_folders": card["drive_folders"], "revision": card["drive_revision"]})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"))
        page = browser.new_page(viewport={"width": width, "height": 795}, color_scheme=theme, device_scale_factor=2)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", respond)
        page.goto("https://fixture.test/web/settings?tab=connections")
        page.locator("#conn-ws-google_drive [data-source-connect]").click()
        dialog = page.locator("#source-connect-dialog")
        expect(dialog.locator(".cloud-pick-empty")).to_be_visible()
        assert not calls
        screenshots = os.environ.get("T48_SCREENSHOTS") if width == 390 else None
        if screenshots:
            page.screenshot(path=os.path.join(screenshots, "t48-google-empty.png"))
        dialog.get_by_role("button", name="Настроить папки").click()
        row = dialog.locator('[data-picker-id="long"]')
        checkbox = row.locator("[data-drive-select]")
        expect(dialog.locator("[data-drive-up]")).to_be_hidden()
        expect(dialog.locator("[data-drive-count]")).to_have_text("Папки не выбраны")
        if width == 320:
            footer = dialog.locator(".cloud-pick-foot")
            body = dialog.locator(".sources-dialog-body")
            assert body.evaluate("el=>el.scrollHeight>el.clientHeight")
            assert (
                footer.bounding_box()["y"] + footer.bounding_box()["height"]
                <= body.bounding_box()["y"] + body.bounding_box()["height"]
            )
            body.evaluate("el=>el.scrollTop=el.scrollHeight")
            assert (
                footer.bounding_box()["y"] + footer.bounding_box()["height"]
                <= body.bounding_box()["y"] + body.bounding_box()["height"]
            )
            last = dialog.locator('[data-picker-id="folder-39"]')
            last.locator("[data-popover-trigger]").click()
            expect(last.get_by_role("menu")).to_be_visible()
            page.keyboard.press("Escape")
            body.evaluate("el=>el.scrollTop=0")
        caption = row.locator("bdi")
        expect(caption).to_have_css("text-overflow", "ellipsis")
        expect(caption).to_have_css("white-space", "nowrap")
        expect(row.locator("[data-drive-open]")).to_have_attribute("title", folder["name"])
        assert caption.evaluate("el=>el.scrollWidth>el.clientWidth")
        checkbox.click()
        expect(checkbox).to_be_checked()
        expect(row.locator("[data-drive-picker-access]")).to_have_text("Названия")
        row.locator("[data-popover-trigger]").click()
        row.get_by_role("menuitem", name="Чтение файлов").click()
        expect(dialog.locator("[data-drive-notice]")).to_have_text("Отказано.")
        expect(row.locator("[data-drive-picker-access]")).to_have_text("Названия")
        deny = False
        row.locator("[data-popover-trigger]").click()
        row.get_by_role("menuitem", name="Чтение файлов").click()
        expect(row.locator("[data-drive-picker-access]")).to_have_text("Чтение")
        row.locator("[data-popover-trigger]").click()
        row.get_by_role("menuitem", name="Чтение и создание .txt").click()
        expect(page.locator("#ui-confirm")).to_contain_text("Google может запросить доступ ко всему Диску")
        page.locator("[data-confirm-cancel]").click()
        expect(row.locator("[data-drive-picker-access]")).to_have_text("Чтение")
        if screenshots:
            page.screenshot(path=os.path.join(screenshots, "t48-google-picker.png"))
        assert dialog.evaluate("d=>d.scrollWidth<=d.clientWidth+1")
        row.locator("[data-drive-open]").click()
        expect(dialog.locator("[data-drive-up]")).to_be_visible()
        expect(dialog.locator('[data-picker-id="child"] [data-drive-select]')).not_to_be_checked()
        dialog.locator("[data-drive-up]").click()
        expect(checkbox).to_be_checked()
        dialog.locator("[data-drive-done]").click()
        dialog.get_by_role("button", name="Настроить папки").click()
        expect(checkbox).to_be_checked()
        expect(row.locator("[data-drive-picker-access]")).to_have_text("Чтение")
        checkbox.click()
        page.locator("[data-confirm-cancel]").click()
        expect(checkbox).to_be_checked()
        checkbox.click()
        page.locator("[data-confirm-accept]").click()
        expect(checkbox).not_to_be_checked()
        expect(dialog.locator("[data-drive-count]")).to_have_text("Папки не выбраны")
        dialog.locator("[data-drive-done]").click()
        expect(dialog.locator(".cloud-pick-empty")).to_be_visible()
        assert calls.count("remove") == 1
        assert not errors, errors
        browser.close()
