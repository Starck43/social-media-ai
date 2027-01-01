"""Offline full Settings connector entry with real Jinja/browser and synthetic network boundaries."""

import os
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, context, environment, offline

__source_only__ = True

URL = "https://fixture.test/web/settings?tab=connections"
CLOUD = "/web/knowledge/folders/22/selections"
DEVICE = "/web/browser-folders/selection-context"
IDENTITY = {"tenant_id": 7, "user_id": 101}


def connection(platform, label, *, id, state="verified", active=True):
    return dict(provider_id=platform, label=label, id=id, state=state, is_active=active)


def make_settings():
    ctx = context("connections")
    ctx.update(
        request=NS(query_params={}, state=NS(tenant_id=7, web_user=NS(id=101))),
        workspace_connection_write=True,
        file_catalog_enabled=True,
        yandex_browse_csrf="fixture-browse",
        workspace_connection_rows=[
            connection("yandex_disk", "Рабочие документы", id=22),
            connection("yandex_disk", "Непроверенное", id=23, state="unverified"),
            connection("yandex_disk", "Отключённое", id=24, active=False),
            connection("mailru_cloud", "Подключённая папка", id=31),
        ],
        connections=[
            dict(
                platform=platform,
                title=title,
                purpose="Тестовое подключение",
                status=None,
                plan_allowed=True,
                is_oauth=False,
                rows=[],
                manual_kinds=[],
            )
            for platform, title in (
                ("local_gateway", "Папки на устройстве"),
                ("yandex_disk", "Яндекс Диск"),
                ("mailru_cloud", "Облако Mail.ru"),
            )
        ],
    )
    return ctx


def render_fragment(env, ctx, platform, *, allowed=True, settings_dialog=True):
    card = next(card for card in ctx["connections"] if card["platform"] == platform)
    return env.get_template("web/_source_connect_card.html").render(
        **ctx,
        card={**card, "plan_allowed": allowed},
        source_connect=platform,
        service_state="unavailable" if not allowed or platform == "local_gateway" else "connected",
        settings_dialog=settings_dialog,
    )


def test_fragment_verified_owner_and_plan_gates_leave_mailru_browse_unchanged():
    env, ctx = environment(), make_settings()
    cases = (
        ("yandex_disk", {}, {}, ["22"]),
        ("yandex_disk", {"allowed": False}, {}, []),
        ("yandex_disk", {"settings_dialog": False}, {}, []),
        ("yandex_disk", {}, {"file_catalog_enabled": False}, []),
        ("yandex_disk", {}, {"workspace_connection_write": False}, []),
        ("local_gateway", {}, {}, []),
        ("local_gateway", {"allowed": False}, {}, []),
        ("local_gateway", {}, {"workspace_connection_write": False}, []),
        ("mailru_cloud", {}, {}, []),
    )
    for platform, fragment_opts, context_opts, expected in cases:
        doc = BeautifulSoup(render_fragment(env, {**ctx, **context_opts}, platform, **fragment_opts), "html.parser")
        assert [row.get("data-folder-connection") for row in doc.select("[data-folder-open]")] == expected
        if platform == "local_gateway":
            assert bool(doc.select_one("[data-device-folders]")) == (
                fragment_opts.get("allowed", True) and context_opts.get("workspace_connection_write", True)
            )
        if not fragment_opts.get("allowed", True):
            assert doc.select_one("[data-plan-gated]")
        if platform == "mailru_cloud":
            assert doc.select_one('form[action="/web/settings/mailru-cloud-connections/31/browse"]')
            assert "Просмотреть папку" in doc.get_text()


def test_real_settings_connector_child_modal_closes_only_itself_on_mobile():
    env, ctx = environment(), make_settings()
    page_html = offline(env.get_template("web/settings.html").render(**ctx)).replace(
        "http://fixture.test", "https://fixture.test"
    )
    calls, page_errors = [], []
    vendor = Path(os.environ.get("SETTINGS_TEST_VENDOR_DIR", "/nonexistent"))

    def respond(route):
        request = route.request
        url = urlsplit(request.url)
        assert url.hostname == "fixture.test", request.url
        if url.path == "/web/settings":
            platform = request.headers.get("x-source-connect")
            if not platform:
                return route.fulfill(content_type="text/html", body=page_html)
            assert request.headers["x-connector-surface"] == "settings"
            assert request.headers["x-app-workspace"] == "7" and request.headers["x-app-user"] == "101"
            assert request.method == "GET"
            calls.append(("connector", platform))
            return route.fulfill(content_type="text/html", body=render_fragment(env, ctx, platform))
        if url.path == DEVICE:
            assert request.method == "GET" and not request.post_data
            calls.append(("device", "scope"))
            return route.fulfill(json=IDENTITY)
        if url.path == CLOUD:
            if request.method == "GET":
                calls.append(("yandex", "scope"))
                return route.fulfill(
                    json={
                        **IDENTITY,
                        "scope": "a" * 32,
                        "csrf": "b" * 64,
                        "revision": "r1",
                        "root_label": "Документы",
                        "root_list_allowed": True,
                        "restrictions": [],
                    }
                )
            form = parse_qs(request.post_data, keep_blank_values=True)
            assert form == {
                "_csrf": ["b" * 64],
                "scope": ["a" * 32],
                "action": ["list"],
                "choice": [""],
                "choices": ["[]"],
                "offset": ["0"],
                "access": ["read"],
            }
            calls.append(("yandex", "list"))
            return route.fulfill(
                json={
                    "revision": "r1",
                    "current": {
                        "label": "Документы",
                        "choice": "c" * 43,
                        "ref": "root-ref",
                        "navigation_allowed": True,
                        "list_allowed": True,
                        "read_allowed": True,
                    },
                    "items": [],
                    "parent": None,
                    "next_offset": None,
                }
            )
        if url.path.startswith("/static/vendor/"):
            asset = vendor / Path(url.path).name
            if asset.is_file():
                return route.fulfill(path=asset)
            return route.fulfill(
                content_type="application/javascript",
                body="window.tailwind = {};" if asset.name == "tailwind.js" else "",
            )
        if url.path.startswith("/static/") and (ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / url.path[1:])
        return route.fulfill(json={})

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"), args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.set_default_timeout(5000)
        page.route("**/*", respond)
        page.goto(URL)
        heading = page.get_by_role("heading", name="Мои подключения")
        expect(heading).to_be_visible()
        assert page.locator(".settings-nav a").first.locator("svg").count() == 1
        parent = page.locator("#source-connect-dialog")
        child = page.locator("#folder-selection-dialog")
        page.evaluate(
            """() => {
            const row = {ref: "test", label: "Проекты", status: "ready"};
            window.FolderDeviceGrants = {supported: () => true, forScope: (user, workspace, verify) => ({
                list: async () => await verify() ? [row] : [],
                revoke: ref => { if (ref === row.ref) row.status = "revoked"; }
            })};
        }"""
        )
        local = page.locator("#conn-ws-local_gateway [data-source-connect]")
        local.click()
        expect(parent.locator(".drive-node-name")).to_contain_text("Проекты")
        expect(child).to_be_hidden()
        revoke = parent.locator("[data-device-action=revoke]")
        menu = parent.locator("[data-device-list] [data-popover-trigger]")
        menu.click()
        revoke.click()
        page.locator("[data-confirm-cancel]").click()
        expect(menu).to_be_focused()
        menu.click()
        revoke.click()
        page.locator("[data-confirm-accept]").click()
        expect(parent.locator(".drive-node-meta")).to_have_text("Доступ отозван")
        assert parent.evaluate("d => d.scrollWidth <= d.clientWidth + 1")
        page.keyboard.press("Escape")
        expect(local).to_be_focused()

        opener = page.locator("#conn-ws-yandex_disk [data-source-connect]")
        opener.click()
        folder_button = parent.locator('[data-folder-open="yandex_disk"]')
        folder_menu = folder_button.locator("xpath=ancestor::*[@data-connector-menu]").locator("[data-popover-trigger]")
        folder_menu.click()
        folder_button.click()
        expect(child.get_by_text("Яндекс Диск · проверенная папка")).to_be_visible()
        expect(parent).to_have_attribute("open", "")
        expect(child.locator("[data-fs-list]")).to_contain_text("Документы")
        rect = child.bounding_box()
        assert rect["x"] >= 0 and rect["x"] + rect["width"] <= 390
        page.keyboard.press("Escape")
        expect(child).to_be_hidden()
        expect(parent).to_be_visible()
        expect(folder_menu).to_be_focused()
        assert parent.locator("[data-folder-receipt]").count() == 0
        page.keyboard.press("Escape")
        expect(parent).to_be_hidden()
        expect(opener).to_be_focused()
        assert calls == [
            ("connector", "local_gateway"),
            ("device", "scope"),
            ("device", "scope"),  # Fresh principal recheck before rendering device-local rows.
            ("device", "scope"),  # Refresh after revocation.
            ("connector", "yandex_disk"),
            ("yandex", "scope"),
            ("yandex", "list"),
        ]
        assert not page_errors
        browser.close()
