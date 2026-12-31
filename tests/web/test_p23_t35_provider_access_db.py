"""Global service policy override on a dedicated disposable PostgreSQL instance."""

import pytest
from bs4 import BeautifulSoup
from pydantic import SecretStr
from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import ConnectorProvider, WorkspaceConnection, WorkspaceConnectionSecret
from app.services.connections.visibility import hidden_providers
from tests.shared.social_owner import platform_owner
from tests.web.test_p23_t18_social_auth_db import _client, _form_csrf
from tests.web.test_web_settings import PASSWORD, _cleanup, _register

pytestmark = pytest.mark.tenancy
ADMIN = "/admin/provider-access"
CONNECTIONS = "/web/settings?tab=connections"


def _admin_csrf(response):
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser").select_one('input[name="csrf_token"]')["value"]


async def test_catalog_owner_override_preserves_private_grants_and_identity(monkeypatch):
    # A global policy edit must never affect another test worker or a durable application.
    async with async_session_maker() as session:
        isolated = await session.scalar(
            text("SELECT current_database() = 'p35http' AND inet_server_addr() IS NULL AND current_user = 'p35test'")
        )
        if not isolated or settings.DB_SCHEMA != "test_schema":
            pytest.skip("Requires the dedicated P23-T35 Unix-socket rehearsal database")
        policies = dict(
            (await session.execute(select(ConnectorProvider.provider_id, ConnectorProvider.superuser_only))).all()
        )
    assert {k for k, restricted in policies.items() if restricted} == {"gmail", "google_calendar"}
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://testserver")
    monkeypatch.setattr(settings, "GOOGLE_AUTH_CLIENT_ID", "owner-client")
    monkeypatch.setattr(settings, "GOOGLE_AUTH_CLIENT_SECRET", "synthetic-owner")
    monkeypatch.setattr(settings, "GOOGLE_CALENDAR_CLIENT_ID", "calendar-client")
    monkeypatch.setattr(settings, "GOOGLE_CALENDAR_CLIENT_SECRET", SecretStr("synthetic-calendar"))
    monkeypatch.setattr(settings, "GMAIL_API_CLIENT_ID", "gmail-client")
    monkeypatch.setattr(settings, "GMAIL_API_CLIENT_SECRET", SecretStr("synthetic-gmail"))
    monkeypatch.setattr(settings, "GMAIL_API_ENABLED", True)
    owner = member = None
    try:
        async with await _client() as admin, await _client() as client:
            owner, _ = await _register(admin, "T35Owner")
            member, tenant_id = await _register(client, "T35Member")
            async with async_session_maker() as session, session.begin():
                conn = WorkspaceConnection(
                    tenant_id=tenant_id,
                    owner_user_id=member.id,
                    platform="calendar",
                    provider_id="google_calendar",
                    auth_method="oauth2",
                    schema_version=1,
                    label="Synthetic calendar",
                    state="verified",
                    account_key="owner-test",
                    config={"calendar_id": "primary", "read_only": True},
                )
                session.add(conn)
                await session.flush()
                session.add(WorkspaceConnectionSecret(connection_id=conn.id, secret_encrypted="opaque-test-marker"))
                assert {"gmail", "gmail_api", "google_calendar"} <= await hidden_providers(session, member.id)
            for key in ("gmail", "google_calendar"):
                denied = await client.get(
                    CONNECTIONS, headers={"X-Source-Connect": key, "X-Connector-Surface": "settings"}
                )
                assert denied.status_code == 404
            async with platform_owner(owner):
                token = _admin_csrf(await admin.get("/admin/login"))
                await admin.post(
                    "/admin/login", data={"username": owner.username, "password": PASSWORD, "csrf_token": token}
                )
                page = await admin.get(ADMIN, follow_redirects=False)
                token = _admin_csrf(page)
                assert "Google Calendar" in page.text and "Gmail" in page.text
                data = dict(provider_id="google_calendar", access="workspace", csrf_token=token)
                assert (await admin.post(ADMIN, data={**data, "csrf_token": "wrong"})).status_code == 403
                changed = await admin.post(ADMIN, data=data, follow_redirects=False)
                assert changed.status_code == 303 and changed.headers["location"] == ADMIN
                async with async_session_maker() as session:
                    assert await hidden_providers(session, member.id) == {"gmail", "gmail_api"}
                    assert not await hidden_providers(session, owner.id)
                cards = await client.get(CONNECTIONS)
                assert 'id="conn-ws-google_calendar"' in cards.text and 'id="conn-ws-gmail"' not in cards.text
                account_token = await _form_csrf(client, "/web/settings?tab=account", "/web/settings/account/avatar")
                forbidden = await client.post(
                    "/web/auth/oauth/google/start",
                    data={"mode": "link", "_csrf": account_token},
                    follow_redirects=False,
                )
                assert forbidden.status_code == 403
                restored = await admin.post(ADMIN, data={**data, "access": "superuser"}, follow_redirects=False)
                assert restored.status_code == 303
                cards = await client.get(CONNECTIONS)
                assert 'id="conn-ws-google_calendar"' not in cards.text
                async with async_session_maker() as session:
                    current = await session.get(WorkspaceConnection, conn.id)
                    assert current.is_active and current.state == "verified"
                    assert (
                        await session.get(WorkspaceConnectionSecret, conn.id)
                    ).secret_encrypted == "opaque-test-marker"
            # A denied SQLAdmin request clears this shared session.
            assert (await client.get(ADMIN, follow_redirects=False)).status_code in {302, 303, 403}
    finally:
        async with async_session_maker() as session, session.begin():
            row = await session.get(ConnectorProvider, "google_calendar")
            row.superuser_only = policies["google_calendar"]
        await _cleanup(owner, member)
