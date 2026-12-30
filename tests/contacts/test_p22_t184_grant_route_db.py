"""Exercise the task chooser and revocation through the authenticated web application."""

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.main import create_application
from tests.contacts.test_p22_t184_worker_db import _prepare_grant, settings_fixture  # noqa: F401
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401
from tests.shared.web_session import session_cookie
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

PROFILES = "/web/contacts/profiles"
CHOICES = f"{PROFILES}/adoption-choices"


async def test_authenticated_chooser_filters_and_revokes_grants(personal_world, monkeypatch):  # noqa: F811
    require_isolated_schema()
    tenant, other_tenant = (workspace.id for workspace in personal_world.tenants)
    owner, co_owner = personal_world.users[:2]
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        target, _, connection, _, ref = await _prepare_grant(tenant, owner)
        second, _, extra, _, second_ref = await _prepare_grant(tenant, owner, "2")

    # No ambient actor or tenant while serving requests. Middleware must resolve both from the signed session.
    app = create_application()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        anonymous = await client.post(CHOICES, headers={"Sec-Fetch-Dest": "empty"})
        assert anonymous.status_code == 401
        client.cookies.set("session", session_cookie(owner, tenant), domain="testserver.local")
        page = await client.get(PROFILES)
        assert page.status_code == 200
        revoke = f"{PROFILES}/{ref}"
        form = BeautifulSoup(page.text, "html.parser").find("form", action=revoke)
        assert form is not None
        assert form.select_one('input[name="workspace_id"]')["value"] == str(tenant)
        auth = {"_csrf": form.select_one('input[name="_csrf"]')["value"], "workspace_id": tenant}
        selected = {**auth, "connection_ids": [connection]}
        for invalid in ({"_csrf": "invalid"}, {"workspace_id": other_tenant}):
            assert (await client.post(CHOICES, data=selected | invalid)).status_code == 403
        with monkeypatch.context() as gate:
            gate.setattr(settings, "CONTACT_PROFILE_SHARING_ENABLED", False)
            assert (await client.post(CHOICES, data=selected)).status_code == 403

        choices = await client.post(CHOICES, data=selected)
        assert choices.status_code == 200
        assert choices.headers["cache-control"] == "no-store"
        assert choices.json() == {
            "items": [{"ref": ref, "contact_id": target, "label": "Chosen", "state": "pending"}],
            "next_before_id": None,
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as peer:
            peer.cookies.set("session", session_cookie(co_owner, tenant), domain="testserver.local")
            private = await peer.post(CHOICES, data=selected)
            assert private.status_code == 200
            assert private.json() == {"items": [], "next_before_id": None}

        revoked = await client.post(revoke, data={**auth, "operation": "revoke"})
        assert revoked.status_code == 303
        assert revoked.headers["location"] == PROFILES
        refreshed = await client.post(CHOICES, data={**auth, "connection_ids": [connection, extra]})
        assert refreshed.status_code == 200
        assert refreshed.json() == {
            "items": [{"ref": second_ref, "contact_id": second, "label": "Chosen2", "state": "pending"}],
            "next_before_id": None,
        }
        stale = await client.post(revoke, data={**auth, "operation": "share"})
        assert stale.status_code == 409
        assert ref not in stale.text
