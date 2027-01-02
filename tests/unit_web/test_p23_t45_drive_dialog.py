"""Real Settings UI with fictional Drive metadata. Never authorize a live account."""

import os
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, context, environment, offline

__source_only__ = True


def test_drive_folder_actions_and_boundaries():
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
        drive_grant_access="read_write",
        drive_create_limit=8192,
        drive_revision="current",
        management_only=False,
    )
    ctx.update(
        connections=[card],
        request=SimpleNamespace(query_params={}, state=SimpleNamespace(tenant_id=7, web_user=SimpleNamespace(id=101))),
        workspace_connection_write=True,
    )
    parent = {"id": "top", "name": "Проекты"}
    folder = {"id": "leaf", "name": "<Отчёты>"}
    calls, errors = [], []
    expire = False

    def respond(route):
        request = route.request
        url = urlsplit(request.url)
        if url.hostname != "fixture.test":
            return route.abort()
        if url.path.startswith("/static/"):
            asset = ROOT / "app" / url.path[1:]
            return route.fulfill(path=asset) if asset.is_file() else route.fulfill(status=404)
        if url.path == "/web/settings":
            if not request.headers.get("x-source-connect"):
                html = offline(env.get_template("web/settings.html").render(**ctx))
            else:
                html = env.get_template("web/_source_connect_card.html").render(
                    **ctx,
                    card=card,
                    source_connect="google_drive",
                    service_state=card["drive_state"],
                    settings_dialog=True,
                )
            return route.fulfill(
                content_type="text/html", body=html.replace("http://fixture.test", "https://fixture.test")
            )
        assert request.method == "POST" and url.path.startswith("/web/settings/oauth/google_drive/")
        fields = parse_qs(request.post_data)
        assert (fields.pop("_csrf"), fields.pop("actor_id"), fields.pop("tenant_id")) == (["fixture"], ["101"], ["7"])
        assert fields.pop("revision") == ["current"]
        action = url.path.rsplit("/", 1)[1]
        calls.append((action, fields))
        if action == "browse" and expire:
            card["drive_state"] = "renew"
            return route.fulfill(
                status=400, json={"error": {"code": "oauth_reauth_required", "message": "Доступ истёк."}}
            )
        if action == "browse":
            return route.fulfill(json={"folders": [folder if fields else parent], "next_page_token": ""})
        if action == "access":
            assert fields == {"folder_id": ["leaf"], "access": ["read_write"]}
            card["drive_folders"][0]["access"] = "read_write"
            return route.fulfill(json={"selected_folders": card["drive_folders"], "revision": "current"})
        if action == "files":
            assert fields == {"folder_id": ["leaf"]}
            return route.fulfill(json={"files": [{"id": "demo", "name": "Тест.txt"}], "next_page_token": ""})
        if action == "read":
            assert fields == {"folder_id": ["leaf"], "file_id": ["demo"]}
            return route.fulfill(json={"name": "Тест.txt", "text": "<strong>Содержимое</strong>"})
        if action in {"prepare-create", "create"}:
            if action == "create":
                assert fields.pop("confirmation") == ["preview-2"]
                if sum(name == "create" for name, _ in calls) <= 2:
                    return route.fulfill(
                        status=400, json={"error": {"code": "drive_create_unknown", "message": "Проверьте папку."}}
                    )
            assert fields == {"folder_id": ["leaf"], "name": ["Новый.txt"], "text": ["Данные"]}
            count = sum(name == "prepare-create" for name, _ in calls)
            return route.fulfill(json={"confirmation": f"preview-{count}", "name": "Новый.txt"})
        if action == "disconnect":
            assert not fields
            card.update(drive_connected=False, drive_state="add", drive_folders=[])
            return route.fulfill(json={})
        assert fields == {"folder_id": ["leaf"]} and action in {"select", "remove"}
        card["drive_folders"] = [dict(folder, path=[parent, folder])] if action == "select" else []
        return route.fulfill(json={"selected_folders": card["drive_folders"]})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"))
        page = browser.new_page(viewport={"width": 360, "height": 840})
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(4000)
        page.route("**/*", respond)
        page.goto("https://fixture.test/web/settings?tab=connections")
        page.locator("#conn-ws-google_drive [data-source-connect]").click()
        dialog = page.locator("#source-connect-dialog")
        expect(dialog.get_by_text("Настроить папки")).to_be_visible()
        assert not calls
        dialog.get_by_text("Настроить папки").click()
        dialog.locator("[data-drive-open]").click()
        expect(dialog.locator("[data-drive-current]")).to_have_text("Проекты")
        dialog.locator("[data-drive-select]").click()
        expect(dialog.locator("[data-drive-select]")).to_be_checked()
        dialog.locator("[data-drive-done]").click()
        row = dialog.locator("[data-drive-id=leaf]")
        expect(row.locator("bdi")).to_have_text("<Отчёты>")
        expect(dialog.locator(".drive-group > summary")).to_contain_text("Проекты")
        assert dialog.evaluate("d => d.scrollWidth <= d.clientWidth + 1")
        row.locator("[data-popover-trigger]").click()
        row.locator("[data-drive-remove]").click()
        page.locator("[data-confirm-cancel]").click()
        assert [item[0] for item in calls] == ["browse", "browse", "select"]
        assert calls[1][1] == {"parent_id": ["top"]}
        row.locator("[data-popover-trigger]").click()
        row.locator("[data-drive-files]").click()
        expect(dialog.locator("[data-drive-texts]")).to_contain_text("Тест.txt")
        expect(dialog.locator("[data-drive-new]")).to_be_hidden()
        expect(dialog.locator("[data-drive-texts] button")).to_be_hidden()
        dialog.locator("[data-drive-back]").click()
        row.locator("[data-popover-trigger]").click()
        row.locator("[data-connector-submenu]").click()
        row.get_by_role("menuitemradio", name="Чтение и запись").click()
        expect(row).to_have_attribute("data-access", "read_write")
        row.locator("[data-popover-trigger]").click()
        row.locator("[data-drive-files]").click()
        dialog.locator("[data-drive-texts] button").click()
        expect(dialog.locator("[data-drive-text]")).to_have_text("<strong>Содержимое</strong>")
        assert not dialog.locator("[data-drive-text] strong").count()
        dialog.locator("[data-drive-back]").click()
        dialog.locator("[data-drive-new]").click()
        dialog.locator("[data-drive-name]").fill("Новый")
        dialog.locator("[data-drive-body]").fill("я" * 4097)
        expect(dialog.locator("[data-drive-save]")).to_be_disabled()
        dialog.locator("[data-drive-body]").fill("Данные")
        dialog.locator("[data-drive-save]").click()
        page.locator("[data-confirm-cancel]").click()
        assert calls[-1][0] == "prepare-create"
        expect(dialog.locator("[data-drive-body]")).to_have_value("Данные")
        dialog.locator("[data-drive-save]").click()
        page.locator("[data-confirm-accept]").click()
        expect(dialog.locator("[data-drive-notice]")).to_have_text("Проверьте папку.")
        expect(dialog.locator("[data-drive-body]")).to_have_value("Данные")
        dialog.locator("[data-drive-save]").click()
        page.locator("[data-confirm-accept]").click()
        expect(dialog.locator("[data-drive-notice]")).to_have_text("Проверьте папку.")
        dialog.locator("[data-drive-back]").click()
        page.locator("[data-confirm-accept]").click()
        dialog.locator("[data-drive-back]").click()
        row.locator("[data-popover-trigger]").click()
        row.locator("[data-drive-files]").click()
        dialog.locator("[data-drive-new]").click()
        dialog.locator("[data-drive-name]").fill("Новый.txt")
        dialog.locator("[data-drive-body]").fill("Данные")
        dialog.locator("[data-drive-save]").click()
        page.locator("[data-confirm-accept]").click()
        expect(dialog.locator("[data-drive-notice]")).to_have_text("Файл «Новый.txt» создан.")
        assert [name for name, _ in calls][-6:] == ["prepare-create", "create", "create", "files", "create", "files"]
        dialog.locator("[data-drive-back]").click()
        row.locator("[data-popover-trigger]").click()
        row.locator("[data-drive-remove]").click()
        page.locator("[data-confirm-accept]").click()
        expect(row).to_have_count(0)
        dialog.locator("[data-drive-disconnect]").click()
        page.locator("[data-confirm-accept]").click()
        expect(dialog.locator("form[action$='/google_drive/start'] button")).to_be_visible()
        assert [item[0] for item in calls[-2:]] == ["remove", "disconnect"]
        dialog.locator("[data-dialog-close]").click()
        tile = page.locator("#conn-ws-google_drive")
        expect(tile.locator(".settings-connector-pill")).to_have_text("Не подключено")
        card.update(drive_connected=True, drive_state="connected")
        expire = True
        page.reload()
        tile.locator("[data-source-connect]").click()
        dialog.get_by_text("Настроить папки").click()
        expect(dialog.get_by_text("Доступ истёк.")).to_be_visible()
        dialog.locator("[data-dialog-close]").click()
        expect(tile.locator(".settings-connector-pill")).to_have_text("Нужен повторный вход")
        expect(tile).to_have_attribute("data-connector-attention", "")
        assert not errors
        browser.close()
