"""Pure template/CSS contracts for shell rail collapse, dropdown IA, and Telegram settings UI."""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from tests.shared.settings_layout_fixtures import context, environment

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


class _Doc(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.forms: list[tuple[dict[str, str | None], list[tuple[str, dict[str, str | None]]]]] = []
        self._form = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        self.tags.append((tag, d))
        if tag == "form":
            self._form = (d, [])
            self.forms.append(self._form)
        elif self._form is not None:
            self._form[1].append((tag, d))

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None


@pytest.mark.parametrize("menu_id", ["desktop", "mobile"])
def test_shell_dropdown_consolidates_account_settings_and_moves_invite_into_workspaces(menu_id):
    ctx = context("owner-team")
    ctx.update(
        menu_id=menu_id,
        account_limits_enabled=True,
        workspaces=[NS(active=True, tenant=ctx["tenant"], role="owner")],
    )
    html = environment().get_template("web/_shell_nav.html").render(**ctx)

    # Collapse toggle is only in desktop brand row with double-chevron icon
    brand = html.split('<div class="shell-brand">', 1)[1].split("</div>", 1)[0]
    if menu_id == "desktop":
        assert "data-sidebar-collapse" in brand
        assert "m13 5-7 7 7 7m6-14-7 7 7 7" in brand
    else:
        assert "data-sidebar-collapse" not in html

    # Single "Настройки аккаунта" entry pointing to first tab; no redundant "Мой аккаунт" or Telegram menu clutter
    assert 'href="/web/settings?tab=account"' in html
    assert "Настройки аккаунта" in html
    assert ">Мой аккаунт<" not in html
    assert ">Настройки<" not in html
    assert "/web/settings/telegram-accounts" not in html

    # "Пригласить в пространство" lives inside the workspace group section
    before_switcher, switcher = html.split("data-shell-workspace-group>", 1)
    switcher = switcher.split('<div class="shell-menu-group">', 1)[0]
    assert "data-invite-open" not in before_switcher
    assert "data-invite-open" in switcher
    assert "Пригласить в пространство" in switcher


def test_settings_account_and_connections_expose_telegram_links():
    env = environment()

    account_html = env.get_template("web/settings.html").render(**context("account"))
    assert "/web/settings/telegram-accounts" not in account_html
    assert "MTProto" not in account_html
    ctx = context("connections")
    card = ctx["connections"][0]
    card.update(platform="telegram", title="Telegram", is_oauth=False)
    card["status"].state = "runtime_disabled"
    html = env.get_template("web/settings.html").render(**ctx)
    assert 'href="/web/settings/telegram-accounts"' in html
    assert 'href="/web/settings/telegram-accounts/workspace"' in html
    assert "история не загружается" in html
    assert "Личные авторизации" not in html

    no_ws_ctx = context("no-workspace")
    no_ws_html = env.get_template("web/settings.html").render(**no_ws_ctx)
    assert 'href="/web/settings/telegram-accounts"' in no_ws_html
    assert 'href="/web/settings/telegram-accounts/workspace"' not in no_ws_html


@pytest.mark.parametrize("mode", ["active", "reauth", "revoked", "empty", "error"])
def test_telegram_accounts_page_keeps_security_contracts_and_clean_markup(mode):
    env = environment()
    ctx = context("account")
    account = dict(
        authorization_id=12,
        provider_id="telegram",
        auth_method="mtproto",
        subject_key="90001",
        revision=2,
        state=mode if mode in {"active", "reauth", "revoked"} else "active",
    )
    ctx.update(
        accounts=[] if mode in {"empty", "error"} else [account],
        account_error="Ошибка загрузки" if mode == "error" else None,
        account_csrf="csrf-personal",
    )
    html = env.get_template("web/telegram_accounts.html").render(**ctx)
    doc = _Doc(html)

    ids = [a["id"] for _, a in doc.tags if "id" in a]
    assert len(ids) == len(set(ids))
    assert sum(tag == "h1" for tag, _ in doc.tags) == 1
    assert not any(tag == "img" for tag, _ in doc.tags)
    assert "Наличие записи не подтверждает" in html
    assert "не завершает сессию на стороне Telegram" in html
    assert ("data-telegram-empty" in html) == (mode == "empty")
    page_main = html.split('<div class="telegram-accounts">', 1)[1].split("</main>", 1)[0]
    assert ('role="alert"' in page_main) == (mode == "error")

    revoke_forms = [f for f in doc.forms if f[0].get("action") == "/web/settings/telegram-accounts/12/revoke"]
    assert len(revoke_forms) == (1 if mode in {"active", "reauth"} else 0)
    for _, fields in revoke_forms:
        inputs = {a["name"]: a for tag, a in fields if tag == "input"}
        assert set(inputs) == {"_csrf", "expected_revision", "confirm"}
        assert inputs["confirm"]["value"] == "revoke-local"


@pytest.mark.parametrize("can_attach", [True, False])
def test_telegram_workspace_grants_page_renders_sections_and_respects_can_attach(can_attach):
    env = environment()
    ctx = context("account")
    ctx.update(
        accounts=[dict(authorization_id=12, subject_key="90001", revision=3)],
        grants=[dict(grant_id=31, authorization_id=12, authorization_revision=3, is_active=True)],
        telegram_sources=[dict(source_id=77, name="Канал новостей")],
        sources_next_after=80,
        can_attach=can_attach,
        grant_error=None,
        grant_csrf="csrf-ws",
    )
    html = env.get_template("web/telegram_workspace_grants.html").render(**ctx)
    doc = _Doc(html)

    ids = [a["id"] for _, a in doc.tags if "id" in a]
    assert len(ids) == len(set(ids))
    assert "выбор" in html.lower()
    assert "не проверяет доступность сессии" in html.lower()
    assert "/web/settings/telegram-accounts/workspace/grants/31/detach" in html
    assert ("/web/settings/telegram-accounts/workspace/accounts/12/attach" in html) is can_attach
    assert "/web/settings/telegram-accounts/workspace/sources/77" in html
    assert "?after_id=80" in html


def test_shell_css_pins_collapse_to_right_border_and_clears_content():
    css = (ROOT / "app/static/css/shell.css").read_text(encoding="utf-8")
    from bs4 import BeautifulSoup
    from playwright.sync_api import sync_playwright

    # Measure the actual rail instead of pinning the old zero-offset declaration.
    doc = BeautifulSoup(environment().get_template("web/settings.html").render(**context("account")), "html.parser")
    for tag in doc.select("link, script"):
        tag.decompose()
    doc.html["data-sidebar-collapsed"] = "true"
    style = doc.new_tag("style")
    style.string = "\n".join(
        (ROOT / f"app/static/css/{layer}.css").read_text(encoding="utf-8")
        for layer in ("theme", "ui", "shell", "work-redesign", "settings")
    )
    doc.head.append(style)
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        page.set_default_timeout(3500)
        page.route("**/*", lambda route: route.abort())
        page.set_content(str(doc), wait_until="domcontentloaded")
        rail = page.locator(".shell-sidebar").bounding_box()
        button = page.locator(".shell-sidebar .shell-collapse").bounding_box()
        content = page.locator(".settings-page").bounding_box()
        assert rail and button and content
        assert 0 <= button["x"] - (rail["x"] + rail["width"]) <= 8
        assert button["x"] + button["width"] <= content["x"]
        browser.close()
    assert "padding-left: 48px;" in css
    assert "@keyframes shell-drawer-in" in css


def test_telegram_picker_prepares_only_an_own_choice_and_requires_consent():
    from playwright.sync_api import sync_playwright

    env = environment()
    tpl = env.get_template("web/telegram_source_account.html")
    ctx = context("account")
    source = NS(source_id=7, name="Новости", external_id="@news", selection_state="unselected", binding_token="token")
    choices = [NS(grant_id=i, authorization_id=i + 10, authorization_revision=2, subject_key=90000 + i) for i in (1, 2)]
    picker = NS(source=source, choices=[], can_edit=True)
    ctx.update(picker=picker, source_error=None, source_csrf="csrf", runtime_enabled=False)
    assert "/7/bind" not in tpl.render(**ctx)
    picker.choices = choices
    picker.can_edit = False
    assert "/7/bind" not in tpl.render(**ctx)
    picker.can_edit = True
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for width, theme in [(390, "dark"), (1440, "light")]:
            page = browser.new_page(viewport={"width": width, "height": 900})
            page.set_default_timeout(2500)
            for count in (1, 2):
                picker.choices = choices[:count]
                html = tpl.render(**ctx).split('<div class="telegram-accounts">', 1)[1].split("</main>", 1)[0]
                css = "".join(
                    (ROOT / f"app/static/css/{name}.css").read_text()
                    for name in ("theme", "ui", "shell", "telegram-accounts")
                )
                js = (ROOT / "app/static/js/shell.js").read_text()
                page.set_content(
                    f'<html class="{theme}"><style>{css}</style><body class="ui-shell">'
                    f'<div class="telegram-accounts">{html}<script>{js}</script></body></html>'
                )
                form = page.locator('form[action$="/bind"]')
                assert not form.evaluate("el => el.checkValidity()")
                if count == 2:
                    assert not form.evaluate("el => new FormData(el).has('grant_choice')")
                    assert form.locator("[name=grant_choice]").first.evaluate("el => el.validity.valueMissing")
                    form.locator("[name=grant_choice]").first.press("Space")
                    page.keyboard.press("ArrowDown")
                else:
                    assert not form.locator("input[type=radio]").count()
                form.locator("[name=confirm]").press("Space")
                data = form.evaluate("el => Object.fromEntries(new FormData(el))")
                assert data == {
                    "_csrf": "csrf",
                    "expected_binding": "token",
                    "confirm": "bind-source",
                    "grant_choice": f"{count}:{count+10}:2",
                }
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.close()
        browser.close()
