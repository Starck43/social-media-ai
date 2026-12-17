"""Offline smoke check for the connector setup page. Run from the repository root."""

from pathlib import Path
from types import SimpleNamespace

import sqladmin
from jinja2 import ChoiceLoader, Environment, FileSystemLoader, PackageLoader
from playwright.sync_api import sync_playwright
from starlette.requests import Request

from app.admin.connector_setup import ROTATION, ConnectorSetupAdmin, _layer, _platform_type, installed_services


def render(workspace):
    env = Environment(
        loader=ChoiceLoader([FileSystemLoader("app/templates"), PackageLoader("sqladmin", "templates")]),
        autoescape=True,
    )
    config = SimpleNamespace(VK_APP_ID="TEST_SECRET", VK_SERVICE_KEY="TEST_SECRET")
    platforms = {_platform_type(name): SimpleNamespace(is_active=name == "vk") for name in ("vk", "telegram")}
    services = installed_services(config, platforms)
    rows = (
        [
            dict(label=label, kind="personal" if i == 0 else "workspace", id=i + 1, **_layer(layer))
            for i, (label, layer) in enumerate(
                [
                    ("Телеграм", "binding_unavailable"),
                    ("Почта", "account_revoked"),
                    ("Диск", "ok"),
                    ("<script>bad()</script>" + "A" * 90, "installation_missing"),
                ]
            )
        ]
        if workspace
        else []
    )
    html = env.get_template("sqladmin/connector_setup.html").render(
        request=Request(dict(type="http", session={}, headers=[])),
        admin=SimpleNamespace(_menu=SimpleNamespace(items=[])),
        url_for=lambda route, **kw: "/" + route + "/" + kw.get("path", ""),
        csrf_token=lambda: "",
        services=services,
        quick_login=[("Google Календарь", "google_calendar", True, "/settings/oauth/google_calendar/callback")],
        diagnostics=rows,
        title=ConnectorSetupAdmin.name,
        workspace_available=workspace,
    )
    assert "TEST_SECRET" not in html and "<script>bad()" not in html
    assert all(method["capability"] in html for service in services for method in service["methods"])
    return html, len(services) + len(rows)


def serve(route, html):
    url = route.request.url
    if url == "http://local/check":
        return route.fulfill(body=html, content_type="text/html")
    for prefix, root in (
        ("http://local/admin:statics/", Path(sqladmin.__file__).parent / "statics"),
        ("http://local/static/", Path("app/static")),
    ):
        if url.startswith(prefix):
            asset = root / url.removeprefix(prefix)
            if asset.is_file() and asset.resolve().is_relative_to(root.resolve()):
                return route.fulfill(path=asset)
    route.abort()


def check(page, workspace):
    html, count = render(workspace)
    page.route("**/*", lambda route: serve(route, html))
    page.goto("http://local/check")
    oauth = page.locator("details.card").first
    oauth.locator("summary").press("Enter")
    assert "GOOGLE_CALENDAR_CLIENT_SECRET" in oauth.inner_text()
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    oauth.locator("summary").press("Enter")
    summaries = page.locator(".connector-row summary")
    opened = page.locator("details.connector-row[open]")
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    assert summaries.count() == count and opened.count() == 0
    assert "Платформа выключена" in summaries.filter(has_text="Телеграм").first.inner_text()
    assert "Сервер настроен" in summaries.filter(has_text="ВКонтакте").inner_text()
    if not workspace:
        assert "Привязки не проверялись" in page.inner_text("body") and "Аккаунтов нет" in page.inner_text("body")
    else:
        assert "Нет замечаний" in page.inner_text("#account-diagnostics")
    for elem in summaries.all():
        label = elem.inner_text()
        elem.focus()
        page.keyboard.press("Enter")
        assert opened.count() == 1 and page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        text = opened.inner_text()
        if "Платформа выключена" in label:
            assert "TELEGRAM_BOT_TOKEN" in text
        if "Битрикс24" in label:
            assert ROTATION["workspace"] in text and ROTATION["personal"] not in text
        if "Привязка к пространству" in label:
            assert "Оператор пространства" in text
        page.keyboard.press("Space")
        assert opened.count() == 0


if __name__ == "__main__":
    with sync_playwright() as playwright:
        for engine in (playwright.chromium, playwright.webkit):
            browser = engine.launch()
            for width, theme in [(320, "light"), (360, "dark"), (768, "light"), (1280, "light"), (1440, "dark")]:
                page = browser.new_page(viewport=dict(width=width, height=1000), color_scheme=theme)
                check(page, workspace=width != 320)
                print(engine.name, width, theme, "OK")
                page.close()
            browser.close()
