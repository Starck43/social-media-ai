"""Owner-only login and independent service gates. No network or application database."""

import sqlite3
from contextlib import asynccontextmanager, closing
from importlib import import_module
from types import SimpleNamespace as NS

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects.sqlite import dialect

from app.admin import provider_access
from app.admin.csrf import CSRFTokenManager, issue_token
from app.core.config import settings
from app.integrations.catalog import PROVIDERS
from app.integrations.email.gmail_connection import GmailConnectionError, _authorize_personal
from app.models import ConnectorProvider
from app.services.auth import social_login
from app.services.calendar.service import calendar_service
from app.services.connections.visibility import hidden_providers, provider_allowed
from app.services.planner.tasks import PlannerUnavailable
from app.web import auth

DEFAULTS = {
    **import_module("migrations.current.0019_p23t35_provider_access").DEFAULTS,
    **import_module("migrations.current.0021_p23t45_google_drive").DEFAULTS,
}

__source_only__ = True


def request(user=None):
    return NS(
        app=NS(state=NS(csrf_manager=CSRFTokenManager("test-only"))),
        state=NS(web_user=user, admin_user=user),
        session={},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user", [None, NS(id=17, is_superuser=False, is_active=True), NS(id=17, is_superuser=True, is_active=False)]
)
async def test_anonymous_and_non_owner_have_no_google_entry(user):
    req = request(user)
    csrf = issue_token(req)
    for mode in ("register", "login", "link", "owner"):
        response = await auth.social_oauth_start(req, "google", mode=mode, next="", token=csrf)
        assert response.status_code == (303 if mode == "owner" else 403)
        assert "accounts.google.com" not in response.headers.get("location", "")
        assert (await auth.social_widget(req, "google", mode=mode, token=csrf)).status_code == 403
    assert (await auth.google_owner_return(req)).status_code == 404
    assert not provider_access.ProviderAccessAdmin().is_accessible(req)
    assert "token" not in req.session


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["login", "register"])
async def test_outstanding_public_grant_never_creates_an_account_or_session(mode):
    req = request()
    identity = social_login.SocialAuthIdentity("google", "same-sub", "same@example.com", "same", "Same")
    pending = social_login.SocialAuthStateStore().issue(
        provider_id="google", mode=mode, browser_session_id="b", redirect_uri=""
    )
    assert (await auth._finish_social_auth(req, identity, pending)).status_code == 403
    assert not req.session


class PolicyRead:
    """Execute the actual SELECT over literal rows. Never open a database file or write a table."""

    def __init__(self, role="user", active=True):
        self.values = DEFAULTS.copy()
        self.role, self.active = role, active

    async def scalars(self, statement):
        sql = str(statement.compile(dialect=dialect(), compile_kwargs={"literal_binds": True}))
        rows = ",".join("(?,?)" for _ in self.values)
        parameters = [value for item in self.values.items() for value in item]
        with closing(sqlite3.connect(":memory:")) as conn:
            return [
                row[0]
                for row in conn.execute(
                    f"WITH connector_providers(provider_id,superuser_only) AS (VALUES {rows}), "
                    "roles(id,codename) AS (VALUES (1,?)), users(id,role_id,is_active) AS (VALUES (17,1,?)) "
                    + sql.replace(settings.DB_SCHEMA + ".", ""),
                    [*parameters, self.role, self.active],
                )
            ]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["user", "operator", "admin", "superuser"])
async def test_default_policy_and_override_preserve_other_providers(role):
    assert DEFAULTS.keys() == PROVIDERS.keys()
    session = PolicyRead(role)
    google = {"google_drive", "google_calendar", "gmail", "gmail_api"}
    assert await hidden_providers(session, 17) == (set() if role == "superuser" else google)
    assert await hidden_providers(session, 18) == google
    session.active = False
    assert await hidden_providers(session, 17) == google
    session.values["gmail"] = False
    session.values["yandex_calendar"] = True
    assert await hidden_providers(session, 17) == {"google_drive", "google_calendar", "yandex_calendar"}
    assert await provider_allowed(session, 17, "gmail_api")
    del session.values["gmail"]
    assert not await provider_allowed(session, 17, "gmail_api")


@pytest.mark.asyncio
async def test_existing_grants_denied_before_secret_or_network():
    session = PolicyRead("admin")
    existing = NS(id=31, provider_id="google_calendar", state="verified", is_active=True)

    async def scalar(query):
        assert query.get_final_froms()[0].name == "workspace_connections"
        return existing

    session.scalar = scalar
    with pytest.raises(PlannerUnavailable):
        await calendar_service._connection(session, 31, (5, 17))
    with pytest.raises(GmailConnectionError, match="connection_denied"):
        await _authorize_personal(session, 5, 17)
    assert existing.is_active and existing.state == "verified"


@pytest.mark.asyncio
async def test_admin_edits_only_one_catalog_row_after_fresh_role_and_csrf(monkeypatch):
    req = request(NS(id=17, is_superuser=True, is_active=True))
    req.method = "POST"
    form = dict(provider_id="gmail", access="workspace", csrf_token="invalid")
    row = ConnectorProvider(provider_id="gmail", superuser_only=True)
    owner = False

    async def fields():
        return form

    async def scalar(statement):
        assert "roles.codename" in str(statement) and 17 in statement.compile().params.values()
        return 17 if owner else None

    async def get(model, key, *, with_for_update):
        assert model is ConnectorProvider and key == "gmail" and with_for_update
        return row

    @asynccontextmanager
    async def scope():
        yield NS(begin=scope, scalar=scalar, get=get)

    req.form = fields
    monkeypatch.setattr(provider_access, "async_session_maker", scope)
    view = provider_access.ProviderAccessAdmin()
    for active, token, key in [
        (True, "invalid", "gmail"),
        (False, issue_token(req), "gmail"),
        (True, issue_token(req), "google"),
    ]:
        owner = active
        form.update(csrf_token=token, provider_id=key)
        with pytest.raises(HTTPException) as error:
            await view.provider_access(req)
        assert error.value.status_code == (400 if key == "google" else 403)
        assert row.superuser_only
    form.update(provider_id="gmail", csrf_token=issue_token(req))
    assert (await view.provider_access(req)).status_code == 303
    assert not row.superuser_only
