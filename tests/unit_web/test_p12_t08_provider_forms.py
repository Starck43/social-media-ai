"""Strict Jinja contract for provider fields, no saved secret projection."""

import runpy
import secrets

from bs4 import BeautifulSoup

from app.integrations.catalog import WORKSPACE_PROVIDERS
from tests.shared.settings_layout_fixtures import ROOT, context, environment

__source_only__ = True
MARKER = secrets.token_hex(18)
expand_mail_cards = runpy.run_path(str(ROOT / "app/web/settings_connector_cards.py"))["expand_mail_cards"]


def test_mail_forms_are_catalog_driven_and_do_not_render_secrets():
    ctx = context("connections")
    ctx.update(
        workspace_connection_write=True,
        workspace_providers=WORKSPACE_PROVIDERS,
        workspace_connection_rows=[
            dict(
                id=41,
                label="Purchasing",
                provider_id="mailru_mail",
                provider_label="Mail.ru",
                auth_method="app_password",
                account_login="mock@mail.ru",
                state="unverified",
                state_label="Сохранено · не проверено",
                checked_at=None,
                is_active=True,
                check_detail="",
                secret_encrypted=MARKER,
                app_password=MARKER,
            )
        ],
    )
    ctx["connections"] = [
        dict(
            platform="email",
            plan_allowed=True,
            title="Почта",
            purpose="Почта",
            is_oauth=False,
            status=None,
            manual_kinds=[],
            rows=[],
            details=None,
            provider_forms=WORKSPACE_PROVIDERS,
        )
    ]
    raw = ctx["connections"][0]
    ctx["connections"] = expand_mail_cards([raw], ctx["workspace_connection_rows"], True)
    env = environment()
    page = BeautifulSoup(env.get_template("web/settings.html").render(**ctx), "html.parser")
    assert len(page.select("[data-mail-card]")) == len(WORKSPACE_PROVIDERS)
    assert not page.select('[data-connector-platform="email"], [type="password"][name="app_password"]')
    for card in ctx["connections"]:
        pid = card["card_key"]
        assert page.select_one(f"#conn-ws-{pid} [data-source-connect={pid}]")
        result = env.get_template("web/_source_connect_card.html").render(
            **dict(ctx, workspace_connection_rows=card["mail_accounts"]),
            card=card,
            source_connect=pid,
            service_state="add",
        )
        doc = BeautifulSoup(result, "html.parser")
        forms = doc.select("form[action='/web/settings/workspace-connections']")
        assert MARKER not in result and MARKER not in str(page)
        assert not doc.select('[name="imap_host"], [name="secret"], [name="tenant_id"]')
        if pid == "gmail":
            # Gmail is Google Account OAuth only; password/IMAP forms are never rendered.
            assert not forms and not doc.select("input[type=password]")
            assert "Google" in result
            continue
        assert forms
        assert {f.select_one("[name=provider_id]")["value"] for f in forms} == {pid}
        for field in card["provider_forms"][0].methods[0].fields:
            assert doc.find(id=f"mail-{pid}-{field.name}")
        assert doc.select_one("input[type=password]") and doc.select_one("[name=account_login]")
        assert "Отправка писем выключена" in result
        assert ("Проверить вход по IMAP" in result) is (pid == "mailru_mail")
    combined = env.get_template("web/_source_connect_card.html").render(
        **ctx, card=raw, source_connect="email", service_state="saved"
    )
    assert {p.id for p in WORKSPACE_PROVIDERS if p.id != "gmail"} == {
        element["data-provider"] for element in BeautifulSoup(combined, "html.parser").select("[data-provider]")
    }


def test_read_only_member_has_no_create_edit_or_network_buttons():
    ctx = context("connections")
    ctx.update(workspace_connection_write=False, workspace_connection_rows=[])
    ctx["connections"] = [
        dict(
            platform="email",
            plan_allowed=True,
            title="Почта",
            purpose="Почта",
            is_oauth=False,
            status=None,
            manual_kinds=[],
            rows=[],
            details=None,
            provider_forms=WORKSPACE_PROVIDERS,
        )
    ]
    ctx["connections"] = expand_mail_cards(ctx["connections"], [], False)
    env = environment()
    html = env.get_template("web/settings.html").render(**ctx)
    assert not BeautifulSoup(html, "html.parser").select("[data-mail-card][data-connection-action]")
    for card in ctx["connections"]:
        fragment = env.get_template("web/_source_connect_card.html").render(
            **ctx, card=card, source_connect=card["card_key"], service_state="unavailable"
        )
        assert not BeautifulSoup(fragment, "html.parser").select("form")
        assert "владелец, соадминистратор и менеджер" in fragment
