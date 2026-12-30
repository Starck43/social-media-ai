"""Synthetic Settings, private picker and browser with all HTTP intercepted."""

from urllib.parse import parse_qs

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import environment
from tests.unit_web.test_connection_settings_attention import URL, browser_routes, settings_context
from tests.unit_web.test_p23_t22_cloud_folders import ACCESS, BROWSE, ORIGIN, PICK, browse, picker

__source_only__ = True


@pytest.mark.parametrize("width,theme", [(360, "dark"), (1280, "light")])
def test_settings_browse_and_selection_use_same_consent_choice(width, theme):
    ctx = settings_context()
    ctx.update(
        yandex_oauth_configured=True,
        disk_write_configured=True,
        yandex_browse_csrf="bound",
        workspace_connection_rows=[
            dict(
                id=7,
                label="Archive",
                provider_id="yandex_disk",
                state="verified",
                is_active=True,
                root_access="read",
                working_folder="/root",
                policy_revision="revision",
            )
        ],
    )
    ctx["connections"].append({**ctx["connections"][2], "platform": "yandex_disk", "title": "Яндекс Диск"})
    posts = []
    review = (
        environment()
        .get_template("web/yandex_permission_consent.html")
        .render(
            choices=[("/root", "read_write")],
            from_sources=False,
            write=True,
            authorize_url="https://oauth.yandex.ru/authorize",
            cloud_nonce="fixture",
        )
    )

    def submit(route):
        assert route.request.is_navigation_request()
        posts.append(parse_qs(route.request.post_data))
        route.fulfill(content_type="text/html", body=review)

    with sync_playwright() as runtime, runtime.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": width, "height": 820}, color_scheme=theme)
        page.set_default_timeout(5000)
        browser_routes(page, ctx)
        page.route(ORIGIN + ACCESS, submit)
        page.route(ORIGIN + BROWSE, lambda route: route.fulfill(content_type="text/html", body=browse(write=True)))
        page.route(ORIGIN + PICK, lambda route: route.fulfill(content_type="text/html", body=picker(write=True)))
        page.goto(URL)
        page.evaluate("theme => window.AppTheme.setMode(theme)", theme)
        page.locator("#conn-ws-yandex_disk [data-source-connect]").click()
        dialog = page.locator("#source-connect-dialog")
        expect(dialog).to_contain_text("редактирование документов")
        expect(dialog).to_contain_text("Разрешение на запись действует на весь Диск")
        expect(dialog).not_to_contain_text("Для записи нужно отдельное подключение Яндекса")
        trigger = dialog.locator("[data-disk-access] [data-popover-trigger]")
        trigger.click()
        page.get_by_role("option", name="Чтение и запись").click()
        expect(page.get_by_role("link", name="Продолжить в Яндексе")).to_be_visible()
        assert posts == [dict(_csrf=["bound"], revision=["revision"], access=["read_write"])]
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.goto(ORIGIN + BROWSE)
        page.locator("[data-popover-trigger]").click()
        page.get_by_role("option", name="Чтение и запись").click()
        page.get_by_role("button", name="Сохранить").click()
        expect(page.get_by_role("link", name="Продолжить в Яндексе")).to_be_visible()
        assert posts[-1]["access"] == ["read_write"] and len(posts) == 2
        page.goto(ORIGIN + PICK)
        page.locator(".cloud-mark").first.click()
        page.locator("[data-popover-trigger]").click()
        page.keyboard.press("End")
        page.keyboard.press("Enter")
        assert page.locator("[name=choices]").evaluate("field => JSON.parse(field.value)[0].access") == "read_write"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_unconfigured_write_is_hidden_and_explained_on_all_three_surfaces():
    from bs4 import BeautifulSoup

    settings = (
        environment()
        .get_template("web/_yandex_disk_connections.html")
        .render(
            card={"platform": "yandex_disk"},
            settings_dialog=True,
            workspace_connection_rows=[
                dict(
                    id=7,
                    label="work",
                    root_access="read",
                    policy_revision="revision",
                    is_active=True,
                    state="verified",
                    provider_id="yandex_disk",
                )
            ],
            workspace_connection_write=True,
            yandex_oauth_configured=True,
            yandex_browse_csrf="csrf",
            csrf="csrf",
        )
    )
    for html in (settings, browse(), picker()):
        doc = BeautifulSoup(html, "html.parser")
        assert not doc.select('[data-popover-option="read_write"]')
        assert "Для записи нужно отдельное подключение Яндекса" in doc.get_text()
        assert doc.select('[data-popover-option="read"]')
