"""Authenticated Settings handler with actor-bound synthetic reads. Never contacts a DB or provider."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from bs4 import BeautifulSoup
from starlette.requests import Request
from starlette.responses import HTMLResponse

from tests.shared.settings_layout_fixtures import context, environment

__source_only__ = True


@pytest.mark.parametrize("settings_surface", [False, True])
def test_provider_and_aggregate_fragments_share_access_not_state(monkeypatch, settings_surface):
    from app.admin import csrf
    from app.integrations.email import gmail_connection
    from app.models.managers.user_credential_manager import user_credentials
    from app.models.managers.workspace_connection_manager import workspace_connections
    from app.services.connections import provider_oauth
    from app.services.social import connections
    from app.web import settings as web
    from app.web import settings_connections

    monkeypatch.setattr(web, "hidden_for_user", AsyncMock(return_value=frozenset()))
    # Named providers have dedicated clients. Custom IMAP is the only password setup.
    monkeypatch.setattr(provider_oauth, "yandex_mail_oauth_configured", lambda: True)
    monkeypatch.setattr(provider_oauth, "mailru_mail_oauth_configured", lambda: True)
    monkeypatch.setattr(gmail_connection, "gmail_configured", lambda: True)
    monkeypatch.setattr(csrf, "issue_token", lambda request: "fixture-csrf")

    def mailbox(id_, provider, state):
        return dict(
            id=id_,
            provider_id=provider,
            state=state,
            state_label=state,
            is_active=True,
            label=f"Mailbox-{id_}",
            account_login=f"fixture-{id_}@example.test",
            provider_label=provider,
            auth_method="app_password",
            checked_at=None,
            check_detail="",
        )

    rows = [mailbox(1, "gmail", "verified"), mailbox(2, "mailru_mail", "reauth"), mailbox(3, "gmail", "unverified")]
    read = AsyncMock(return_value=(rows, True))
    monkeypatch.setattr(workspace_connections, "list_for_actor", read)
    vault = AsyncMock(return_value=[])
    monkeypatch.setattr(user_credentials, "web_metadata_for_user", vault)
    monkeypatch.setattr(connections, "connection_statuses", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        settings_connections,
        "load_calendar_connections_view",
        AsyncMock(
            return_value=dict(
                items=[],
                selected_connection_id=None,
                choice_required=False,
            )
        ),
    )
    monkeypatch.setattr(settings_connections, "load_slack_connections_view", AsyncMock(return_value=[]))
    monkeypatch.setattr(web, "_yandex_browse_csrf", lambda request: "fixture")
    env = environment()

    def render(request, template, **ctx):
        return HTMLResponse(env.get_template(template).render(**dict(context("connections"), **ctx)))

    monkeypatch.setattr(web, "render", render)

    def fetch(key, tenant=None):
        headers = [(b"x-source-connect", key.encode())]
        if settings_surface:
            headers.append((b"x-connector-surface", b"settings"))
        request = Request(
            dict(
                type="http",
                app=NS(state=NS()),
                path="/web/settings",
                query_string=b"tab=connections",
                headers=headers,
            )
        )
        request.state.web_user = NS(id=11, is_active=True, username="Test")
        request.state.tenant = tenant or NS(id=3, is_active=True)
        request.state.tenant_id = 3
        request.state.memberships = [NS(channel="web", is_active=True, tenant_id=3, user_id=11)]
        request.state.web_perms = NS(can_manage_workspace=lambda tid: tid == 3, can=lambda *_: False)
        result = asyncio.run(web.settings_page(request))
        read.assert_awaited_with(tenant_id=3, actor_id=11)
        vault.assert_awaited_with(user_id=11)
        doc = BeautifulSoup(result.body, "html.parser")
        return result, doc

    for key, state, accounts in [
        ("gmail", "add" if settings_surface else "unavailable", {"1", "3"} if settings_surface else set()),
        ("mailru_mail", "renew", {"2"}),
        ("custom_mail", "add", set()),
        ("email", "renew", {"1", "2", "3"}),
    ]:
        result, doc = fetch(key)
        assert result.status_code == 200 and result.headers["cache-control"] == "private, no-store"
        assert doc.section["data-connector-platform"] == key and doc.section["data-service-state"] == state
        assert {r["data-workspace-connection"] for r in doc.select("[data-workspace-connection]")} == accounts
        forms = {f["value"] for f in doc.select("form [name=provider_id]")}
        assert forms == ({"custom_mail"} if key in {"custom_mail", "email"} else set())
        offers = {f["action"].split("/")[4] for f in doc.select('form[action*="/mail-connections/"]')}
        assert offers == {"email": {"yandex_mail", "mailru_mail"}, "mailru_mail": {"mailru_mail"}}.get(key, set())
        if key == "gmail":
            assert not doc.select('input[type="password"], a[href*="accounts.google.com/o/oauth2"]')
    rows[2]["state"] = "verified"
    assert fetch("gmail")[1].section["data-service-state"] == ("add" if settings_surface else "unavailable")
    assert fetch("email")[1].section["data-service-state"] == "renew"
    read.return_value = rows, False
    _, reader = fetch("mailru_mail")
    assert reader.section["data-service-state"] == "unavailable"
    assert not reader.select("form, [data-connector-attention-action]")
    assert fetch("unknown_mail")[0].status_code == 404

    # The configured Gmail API grant never becomes an IMAP account, and its
    # preview, verified profile and session CSRF only appear inside Settings.
    issued_to = []
    monkeypatch.setattr(
        csrf, "issue_token", lambda request: issued_to.append(request.state.web_user.id) or "bound-csrf"
    )
    google_account = mailbox(4, "gmail_api", "verified")
    google_account["auth_method"] = "oauth2_metadata"
    rows[0]["state"] = rows[2]["state"] = "unverified"
    read.return_value = [*rows, google_account], True
    _, gmail_card = fetch("gmail")
    _, aggregate_card = fetch("email")
    assert {r["data-workspace-connection"] for r in gmail_card.select("[data-workspace-connection]")} == (
        {"1", "3"} if settings_surface else set()
    )
    assert "fixture-4@example.test" not in aggregate_card.get_text()
    assert aggregate_card.section["data-service-state"] == "renew"
    if settings_surface:
        assert gmail_card.section["data-service-state"] == "connected"
        assert "fixture-4@example.test" in gmail_card.get_text()
        assert (
            gmail_card.select_one('form[action="/settings/oauth/gmail/disconnect"] [name="_csrf"]')["value"]
            == "bound-csrf"
        )
        assert issued_to == [11]
    else:
        assert gmail_card.section["data-service-state"] == "unavailable"
        assert "fixture-4@example.test" not in gmail_card.get_text()
        assert not gmail_card.select('form[action^="/settings/oauth/gmail/"]')
        assert not issued_to

    # Denying the aggregate entitlement must also deny each of its named IMAP launchers.
    from app.integrations.catalog import task_capabilities
    from app.services.tenancy import entitlements

    monkeypatch.setattr(
        task_capabilities, "connector_product_capabilities", lambda key: ("fixture.mail",) if key == "email" else ()
    )
    monkeypatch.setattr(
        entitlements,
        "decide",
        lambda *_: NS(allowed=False, denials=[dict(capability="fixture.mail", reason="plan_denied")]),
    )
    read.return_value = rows, True
    for key in ("email", "gmail", "mailru_mail"):
        result, denied = fetch(key, NS(id=3, is_active=True, plan="fixture"))
        assert result.status_code == 200 and denied.section["data-service-state"] == "unavailable"
        # The subscription denies login/check/use. Unlike Sources, the
        # actor's Settings must still allow revocation of saved mailboxes.
        assert not denied.select("[data-connector-attention-action], form[data-connect-navigate], input[type=password]")
        if settings_surface and key in {"gmail", "mailru_mail"}:
            expected = {"1", "3"} if key == "gmail" else {"2"}
            assert {r["data-workspace-connection"] for r in denied.select("[data-workspace-connection]")} == expected
            forms = denied.select("form")
            assert {form["action"] for form in forms} == {
                f"/web/settings/workspace-connections/{id_}/disable" for id_ in expected
            }
            assert all(form.has_attr("data-confirm") and form.select_one("[name=_csrf]") for form in forms)
        else:
            assert not denied.select("form, [data-workspace-connection]")
        assert "Недоступно" in denied.get_text() and "Mailbox-" not in denied.get_text()


@pytest.mark.parametrize(
    "view,allowed,visible,stored,expected,caption",
    [
        (True, True, True, "verified", "connected", "Подключено"),
        (True, True, True, "unverified", "saved", "Доступ не проверен"),
        (True, True, True, "reauth", "renew", "Нужен повторный вход"),
        (True, True, False, "verified", "add", "Не подключено"),
        (True, False, True, "verified", "unavailable", "Недоступно"),
        (False, True, True, "verified", "unavailable", "Недоступно"),
    ],
)
def test_onec_catalog_uses_only_available_owned_state(monkeypatch, view, allowed, visible, stored, expected, caption):
    from app.integrations.onec.connections import OneCConnectionService
    from app.models.managers.workspace_connection_manager import ConnectionDenied
    from app.web.settings_connector_cards import onec_tile_state

    owned = AsyncMock(return_value=[dict(is_active=True, state=stored)])
    if not allowed:
        owned.side_effect = ConnectionDenied()
    monkeypatch.setattr(OneCConnectionService, "list_for_actor", owned)
    state = asyncio.run(
        onec_tile_state(
            tenant_id=7,
            actor_id=9,
            rows=[dict(provider_id="onec", is_active=visible), dict(provider_id="gmail", is_active=True)],
            can_view=view,
            can_write=True,
        )
    )
    assert state == expected
    if view and visible:
        owned.assert_awaited_once_with(tenant_id=7, actor_id=9)
    else:
        owned.assert_not_awaited()

    ctx = context("connections")
    ctx["connections"] = [dict(ctx["connections"][0], platform="onec", title="1С", tile_state=state, status=None)]
    tile = BeautifulSoup(environment().get_template("web/settings.html").render(**ctx), "html.parser").select_one(
        "#conn-ws-onec"
    )
    assert tile.select_one(".settings-connector-pill").get_text(strip=True) == caption
    assert ("settings-connector-card--active" in tile["class"]) == (state == "connected")
