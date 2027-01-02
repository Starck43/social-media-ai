"""Check the Settings dialog with synthetic responses only. No DB or provider traffic."""

import json
import os
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, context, environment, offline

__source_only__ = True


def disk_context():
    ctx = context("connections")
    ctx.update(
        connections=[
            dict(
                platform="yandex_disk",
                title="Яндекс Диск",
                purpose="Файлы",
                is_oauth=False,
                status=None,
                rows=[],
                manual_kinds=[],
                plan_allowed=True,
            )
        ],
        workspace_connection_rows=[
            dict(
                id=17,
                label="Disk",
                provider_id="yandex_disk",
                is_active=True,
                state="verified",
                working_folder="disk:/Projects/<Annual>",
            )
        ],
        workspace_connection_write=True,
        yandex_oauth_configured=True,
        file_catalog_enabled=False,
        yandex_browse_csrf="browse-only",
        yandex_service_revision="service-v1",
        csrf="settings-only",
    )
    return ctx


def fragment(env, ctx, settings=True):
    return env.get_template("web/_source_connect_card.html").render(
        **ctx,
        card=ctx["connections"][0],
        source_connect="yandex_disk",
        settings_dialog=settings,
        service_state="connected" if any(row["is_active"] for row in ctx["workspace_connection_rows"]) else "add",
    )


def test_disable_is_scoped_to_settings_and_current_permissions():
    env, ctx = environment(), disk_context()
    source = BeautifulSoup(fragment(env, ctx, False), "html.parser")
    assert source.select_one('form[action$="/disable"]') is None
    assert source.select_one("details:not([open])")
    assert ctx["workspace_connection_rows"][0]["working_folder"] not in source.get_text()
    assert "Annual" not in env.get_template("web/settings.html").render(**ctx)
    revision = ctx.pop("yandex_service_revision")
    incomplete = BeautifulSoup(fragment(env, ctx), "html.parser")
    assert incomplete.select_one('form[action$="/disconnect"]') is None
    assert incomplete.select_one('form[action$="/17/disable"]')
    ctx["yandex_service_revision"] = revision
    ctx["workspace_connection_write"] = False
    viewer = BeautifulSoup(fragment(env, ctx), "html.parser")
    assert viewer.select_one(".drive-node-name")["title"] == "disk:/Projects/<Annual>"
    assert "/17/disable" not in str(viewer)
    assert viewer.select_one('form[action$="/oauth/start"]') is None


def test_yandex_projection_only_includes_active_folder_on_opt_in():
    from app.models.managers.workspace_connection_manager import _projection

    row = SimpleNamespace(
        id=17,
        label="Disk",
        provider_id="yandex_disk",
        auth_method="oauth_token",
        config={"file_policy": {"root": "disk:/Projects/<Annual>", "restrictions": ["private"]}, "other": "private"},
        state="verified",
        check_code=None,
        checked_at=None,
        is_active=True,
    )
    ordinary = _projection(row)
    assert _projection(row, include_yandex_folder=True) == {**ordinary, "working_folder": "disk:/Projects/<Annual>"}
    assert "working_folder" not in ordinary
    row.is_active = False
    assert "working_folder" not in _projection(row, include_yandex_folder=True)
    row.is_active = True
    row.provider_id = "mailru_cloud"
    assert "working_folder" not in _projection(row, include_yandex_folder=True)


def test_disk_settings_can_add_folder_or_start_reauthorization():
    env, ctx = environment(), disk_context()
    doc = BeautifulSoup(fragment(env, ctx), "html.parser")
    assert doc.select_one('form[action$="/oauth/start"] button').get_text(strip=True) == "Настроить папки и доступ"
    ctx["workspace_connection_rows"][0]["state"] = "reauth"
    doc = BeautifulSoup(fragment(env, ctx), "html.parser")
    assert "Требуется повторный вход" in doc.get_text()
    form = doc.select_one('form[action$="/oauth/start"]')
    assert form.has_attr("data-connect-navigate")
    assert form.select_one("button").get_text(strip=True) == "Войти заново"
    assert "Повторный вход создаст новое подключение" in form.select_one("button")["data-confirm"]
    assert "Какие права получит приложение" not in doc.get_text()


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_disk_disconnect_requires_confirmation_and_refreshes_settings(width):
    env, ctx = environment(), disk_context()
    submissions = []
    ctx["request"].state = SimpleNamespace(tenant_id=7, web_user=SimpleNamespace(id=101))
    source = dict(id=17, revision="current", root="/Projects/<Annual>", roots=["/Projects/<Annual>", "/Other"])
    source["mounts"] = [
        {"path": "/Projects/<Annual>", "id": 17, "access": "read", "state": "verified"},
        {"path": "/Other", "id": 28, "access": "list", "state": "verified"},
    ]
    source["alternatives"] = [{"id": 28, "revision": "other"}] if width == 390 else []
    ctx["yandex_picker_sources"] = [source]
    expired = False
    ctx["workspace_connection_rows"].append(
        dict(
            id=28,
            label="Disk",
            provider_id="yandex_disk",
            is_active=True,
            state="verified",
            working_folder="disk:/Other",
            root_access="list",
            policy_revision="v1",
        )
    )

    def respond(route):
        request = route.request
        url = urlsplit(request.url)
        if url.hostname != "fixture.test":
            return route.abort()
        if url.path.startswith("/static/"):
            asset = ROOT / "app" / url.path[1:]
            return route.fulfill(path=asset) if asset.is_file() else route.fulfill(status=404)
        if url.path == "/web/settings":
            if request.headers.get("x-source-connect") == "yandex_disk":
                assert request.headers["x-connector-surface"] == "settings"
                return route.fulfill(content_type="text/html", body=fragment(env, ctx))
            return route.fulfill(
                content_type="text/html", body=offline(env.get_template("web/settings.html").render(**ctx))
            )
        if request.method == "POST":
            submissions.append((url.path, parse_qs(request.post_data)))
            if "/picker/" in url.path:
                assert request.headers["x-app-workspace"] == "7" and request.headers["x-app-user"] == "101"
                fields = parse_qs(request.post_data)
                first_grant = "/17/picker/" in url.path
                assert fields.pop("_csrf") == ["browse-only"]
                assert fields.pop("revision") == ["current" if first_grant else "other"]
                assert fields.pop("tenant_id") == ["7"] and fields.pop("actor_id") == ["101"]
                if url.path.endswith("/browse"):
                    assert not fields
                    if expired or (width == 390 and first_grant):
                        return route.fulfill(
                            status=401,
                            json={"error": {"code": "oauth_reauth_required", "message": "Войдите в Яндекс ID заново."}},
                        )
                    return route.fulfill(
                        json={
                            "folders": [
                                {"id": "/Other", "name": "Other"},
                                {"id": "/New", "name": "New"},
                            ],
                            "next_page_token": "",
                        }
                    )
                assert url.path.endswith("/save")
                assert json.loads(fields["choices"][0]) == [{"path": "/New", "access": "read"}]
                source["roots"].append("/New")
                source["mounts"].append({"path": "/New", "id": 31, "access": "read", "state": "verified"})
                ctx["workspace_connection_rows"].append(
                    dict(
                        id=31,
                        label="Disk",
                        provider_id="yandex_disk",
                        is_active=True,
                        state="verified",
                        working_folder="/New",
                        root_access="read",
                        policy_revision="v1",
                    )
                )
                return route.fulfill(json={"ok": True})
            if url.path.endswith("/disconnect"):
                for row in ctx["workspace_connection_rows"]:
                    row.update(is_active=False, state="disabled")
                return route.fulfill(status=303, headers={"Location": "/web/settings?tab=connections"})
            connection_id = int(url.path.split("/")[-2])
            row = next(row for row in ctx["workspace_connection_rows"] if row["id"] == connection_id)
            if url.path.endswith("/access"):
                row.update(root_access="read", policy_revision="v2")
            else:
                row.update(is_active=False, state="disabled")
            return route.fulfill(status=303, headers={"Location": "/web/settings?tab=connections"})
        return route.fulfill(status=404)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"))
        page = browser.new_page(viewport={"width": width, "height": 844}, device_scale_factor=2)
        page.set_default_timeout(4000)
        page.route("**/*", respond)
        page.goto("http://fixture.test/web/settings?tab=connections")
        tile = page.locator("#conn-ws-yandex_disk")
        tile.locator("[data-source-connect]").click()
        dialog = page.locator("#source-connect-dialog")
        first = dialog.locator('[data-yandex-connection="17"]')
        second = dialog.locator('[data-yandex-connection="28"]')
        button = first.get_by_role("menuitem", name="Отключить папку", exact=True)
        branch = dialog.locator(".drive-group > summary").filter(has_text="Projects")
        branch.press("Enter")
        expect(first).to_be_hidden()
        branch.press("Space")
        expect(first.locator("bdi").filter(has_text="<Annual>")).to_be_visible()
        expect(second.locator("bdi").filter(has_text="Other")).to_be_visible()
        expect(first.locator(".connector-current-access")).to_have_text("Чтение")
        expect(button).to_be_hidden()
        if width == 390:
            page.evaluate("document.documentElement.classList.add('dark')")
        assert dialog.evaluate("d => d.scrollWidth <= d.clientWidth + 1")
        assert not dialog.locator(".settings-connector-subcard").count()
        disconnect = dialog.get_by_role("button", name="Отключить", exact=True)
        manage = dialog.get_by_role("button", name="Добавить папку")
        assert second.bounding_box()["y"] < manage.bounding_box()["y"] < disconnect.bounding_box()["y"]
        other_account = dialog.get_by_role("button", name="Подключить другой аккаунт")
        expect(other_account).to_be_visible()
        if width == 390 and os.environ.get("T48_SCREENSHOTS"):
            page.screenshot(path=os.path.join(os.environ["T48_SCREENSHOTS"], "t48-yandex-home.png"))
        other_account.click()
        expect(page.locator("#ui-confirm")).to_contain_text("Яндекс может разрешить чтение всего Диска")
        page.locator("[data-confirm-cancel]").click()
        assert not submissions
        manage.click()
        expect(dialog.locator("[data-drive-select]").first).to_be_disabled()
        expect(dialog.locator("[data-drive-select]").first).to_be_checked()
        expect(dialog.locator("[data-picker-id='/Other'] [data-drive-picker-access]")).to_have_text("Названия")
        expect(dialog.locator("[data-drive-up]")).to_be_hidden()
        new_row = dialog.locator("[data-picker-id='/New']")
        new_row.locator("[data-drive-select]").check()
        expect(new_row.locator("[data-drive-picker-access]")).to_have_text("Названия")
        new_row.locator("[data-popover-trigger]").click()
        new_row.get_by_role("menuitem", name="Чтение файлов").click()
        expect(new_row.locator("[data-drive-picker-access]")).to_have_text("Чтение")
        if width == 390 and os.environ.get("T48_SCREENSHOTS"):
            page.screenshot(path=os.path.join(os.environ["T48_SCREENSHOTS"], "t48-yandex-picker.png"))
        dialog.get_by_role("button", name="Подключить", exact=True).click()
        expect(dialog.locator('[data-yandex-connection="31"]')).to_be_visible()
        opened = [17, 28] if width == 390 else [17]
        expected = [f"/web/settings/yandex-connections/{key}/picker/browse" for key in opened]
        expected.append(f"/web/settings/yandex-connections/{opened[-1]}/picker/save")
        assert [url for url, _ in submissions] == expected
        manage.click()
        expect(new_row.locator("[data-drive-select]")).to_be_checked()
        expect(new_row.locator("[data-drive-select]")).to_be_disabled()
        expect(new_row.locator("[data-drive-picker-access]")).to_have_text("Чтение")
        new_row.locator("[data-popover-trigger]").click()
        new_row.get_by_role("menuitem", name="Настройки папки").click()
        expect(dialog.locator("[data-drive-home]")).to_be_visible()
        expect(dialog.locator('[data-yandex-connection="31"]')).to_be_visible()
        expired = True
        manage.click()
        expect(dialog.get_by_role("button", name="Войти заново")).to_be_visible()
        expect(manage).to_be_hidden()
        assert submissions[-1][0].endswith("/picker/browse")
        expired = False
        submissions.clear()
        disconnect.click()
        page.locator("[data-confirm-cancel]").click()
        assert not submissions
        second.locator("[data-popover-trigger]").click()
        second.locator("[data-connector-submenu]").click()
        second.get_by_role("menuitemradio", name="Чтение").click()
        expect(second.locator('[name="revision"][value="v2"]')).to_have_count(1)
        assert submissions.pop() == (
            "/web/settings/yandex-connections/28/access",
            {
                "_csrf": ["browse-only"],
                "revision": ["v1"],
                "access": ["read"],
            },
        )
        first.locator("[data-popover-trigger]").click()
        button.click()
        expect(page.locator("#ui-confirm-message")).to_contain_text("disk:/Projects/<Annual>")
        page.locator("[data-confirm-cancel]").click()
        assert not submissions
        expect(first.locator("[data-popover-trigger]")).to_be_focused()
        first.locator("[data-popover-trigger]").click()
        button.click()
        page.locator("[data-confirm-accept]").click()
        expect(first).to_have_count(0)
        expect(first.locator("bdi").filter(has_text="<Annual>")).to_have_count(0)
        expect(second.locator("bdi").filter(has_text="Other")).to_be_visible()
        expect(button).to_have_count(0)
        dialog.locator("[data-dialog-close]").click()
        expect(tile.locator(".settings-connector-pill")).to_have_text("Подключено")
        tile.locator("[data-source-connect]").click()
        disconnect.click()
        expect(page.locator("#ui-confirm-message")).to_contain_text("Все ваши папки")
        page.locator("[data-confirm-accept]").click()
        expect(second).to_have_count(0)
        expect(dialog.get_by_text("Подключить через Яндекс ID", exact=True)).to_be_visible()
        dialog.locator("[data-dialog-close]").click()
        expect(tile.locator(".settings-connector-pill")).to_have_text("Не подключено")
        assert submissions == [
            ("/web/settings/yandex-connections/17/disable", {"_csrf": ["settings-only"]}),
            ("/web/settings/yandex-connections/disconnect", {"_csrf": ["browse-only"], "revision": ["service-v1"]}),
        ]
        browser.close()


def test_google_disconnect_is_visible_even_if_reconnect_is_unavailable():
    html = (
        environment()
        .get_template("web/_gmail_oauth_actions.html")
        .render(
            card=dict(
                gmail_oauth_offer=False,
                gmail_oauth_state="reauth",
                gmail_oauth_tenant=7,
                gmail_oauth_actor=11,
                gmail_oauth_csrf="scoped",
            )
        )
    )
    form = BeautifulSoup(html, "html.parser").select_one('form[action="/settings/oauth/gmail/disconnect"]')
    assert form is not None and not form.find_parent("details")
    assert form.select_one('[name="_csrf"]')["value"] == "scoped"


def test_telegram_disconnect_opens_workspace_grants_without_opening_login():
    ctx = context("connections")
    ctx.update(
        request={"headers": {"X-Source-Connect": "telegram", "X-Connector-Surface": "settings"}},
        can_attach=False,
        service_state="connected",
    )
    html = environment().get_template("web/telegram_login.html").render(**ctx)
    link = BeautifulSoup(html, "html.parser").select_one('a[href="/web/settings/telegram-accounts/workspace"]')
    assert "Отключить" in link.text and not link.find_parent("details")
    assert "<form" not in html


def test_disk_management_shows_only_current_folders():
    env, ctx = environment(), disk_context()
    ctx["workspace_connection_rows"].insert(
        0, dict(id=16, label="Old", provider_id="yandex_disk", is_active=False, state="disabled")
    )
    doc = BeautifulSoup(fragment(env, ctx), "html.parser")
    assert [node["data-yandex-connection"] for node in doc.select("[data-yandex-connection]")] == ["17"]
    assert "Old" not in doc.text and "№" not in doc.text and "Отключено" not in doc.text
    assert "Управление подключениями" not in doc.text
    assert doc.select_one(".drive-node-name")["title"] == "disk:/Projects/<Annual>"
    assert doc.select_one('form[action$="/17/disable"]')
