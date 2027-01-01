"""PostgreSQL disconnect regression. Only DNS and provider HTTP are simulated."""

import socket
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import BITRIX24_OAUTH_METHOD, CATALOG_VERSION
from app.integrations.oauth import OAuthFlowError, WorkspaceOAuthService, encode_secret_bundle
from app.models import ActionAuditEvent, WorkspaceConnection, WorkspaceConnectionSecret
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def oauth_connection(personal_world, monkeypatch):
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    owner = personal_world.users[0]
    tenant = personal_world.tenants[0].id
    now = datetime.now(timezone.utc)
    async with async_session_maker.begin() as session:
        row = WorkspaceConnection(
            tenant_id=tenant,
            owner_user_id=owner.id,
            platform="bitrix24",
            provider_id="bitrix24",
            auth_method="oauth2",
            schema_version=CATALOG_VERSION,
            account_key="fixture.invalid",
            label="Synthetic portal",
            config={},
            state="verified",
            checked_at=now,
            check_code="ok",
        )
        session.add(row)
        await session.flush()
        connection_id = row.id
        session.add(
            WorkspaceConnectionSecret(
                connection_id=connection_id,
                secret_encrypted=encode_secret_bundle(
                    access_token="fixture-access", refresh_token="fixture-refresh", expires_at=now + timedelta(hours=1)
                ),
            )
        )
    try:
        yield connection_id
    finally:
        # The immutable event otherwise prevents deletion of this fixture's tenant.
        async with async_session_maker.begin() as session:
            await session.execute(text("SELECT set_config('app.action_audit_retention', 'on', true)"))
            await session.execute(
                delete(ActionAuditEvent).where(
                    ActionAuditEvent.tenant_id == tenant,
                    ActionAuditEvent.action == "connector.revoke",
                    ActionAuditEvent.resource_id == str(connection_id),
                )
            )


async def test_disconnect_commits_scoped_audit_and_clears_secret(personal_world, oauth_connection):
    world = personal_world
    tenant = world.tenants[0].id
    owner = world.users[0]
    requests = []

    def resolve(host, port):
        assert (host, port) == ("oauth.bitrix.info", 443)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    def revoke(request):
        requests.append(request)
        assert request.method == "POST"
        assert str(request.url) == BITRIX24_OAUTH_METHOD.revoke_url
        assert parse_qs(request.content.decode()) == {"token": ["fixture-refresh"]}
        return httpx.Response(200, json={"revoked": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(revoke)) as client:
        service = WorkspaceOAuthService(resolver=resolve, http_client=client)
        # Both are active workspace owners, but neither owns this connection in their workspace.
        for actor, workspace in ((world.users[1], tenant), (world.users[2], world.tenants[1].id)):
            with tenant_scope(workspace), permission_scope(actor, is_owner=True), pytest.raises(OAuthFlowError) as exc:
                await service.disconnect(tenant_id=workspace, actor_id=actor.id, connection_id=oauth_connection)
            assert exc.value.code == "connection_denied"
        assert not requests
        with tenant_scope(tenant), permission_scope(owner, is_owner=True):
            view = await service.disconnect(tenant_id=tenant, actor_id=owner.id, connection_id=oauth_connection)
        assert len(requests) == 1
        assert view["state"] == "disabled" and view["is_active"] is False
        assert "fixture-refresh" not in str(view) and "fixture-access" not in str(view)

    # A new session proves the provider response was followed by a successful commit.
    async with async_session_maker() as session:
        row = await session.get(WorkspaceConnection, oauth_connection)
        secret = await session.get(WorkspaceConnectionSecret, oauth_connection)
        assert row.state == "disabled" and not row.is_active
        assert row.checked_at is None and row.check_code is None
        assert secret.secret_encrypted == ""
        event = (
            await session.scalars(
                select(ActionAuditEvent).where(
                    ActionAuditEvent.tenant_id.in_([space.id for space in world.tenants]),
                    ActionAuditEvent.action == "connector.revoke",
                )
            )
        ).one()
        assert (event.tenant_id, event.actor_kind, event.actor_id) == (tenant, "user", str(owner.id))
        assert (event.resource_kind, event.resource_id, event.outcome) == (
            "connection",
            str(oauth_connection),
            "succeeded",
        )
        assert (event.reason_code, event.request_id, event.receipt_ref, event.job_id) == (None, None, None, None)


async def test_revoke_checks_reject_wrong_action_resource_or_reason(personal_world):
    # Bypass the manager only for malformed rows to exercise PostgreSQL CHECKs directly.
    for action, resource, outcome, reason in (
        ("connector.unregistered", "connection", "succeeded", None),
        ("connector.authorize", "local_connector", "succeeded", None),
        ("connector.authorize", None, "succeeded", None),
        ("connector.authorize", "connection", "unknown", "launch_unconfirmed"),
        ("connector.revoke", "local_connector", "succeeded", None),
        ("connector.revoke", None, "succeeded", None),
        ("connector.revoke", "connection", "unknown", None),
        ("connector.revoke", "connection", "unknown", "launch_unconfirmed"),
        ("connector.revoke", "connection", "succeeded", "operation_unconfirmed"),
    ):
        async with async_session_maker() as session:
            session.add(
                ActionAuditEvent(
                    tenant_id=personal_world.tenants[0].id,
                    event_id=uuid4().hex,
                    actor_kind="user",
                    actor_id=str(personal_world.users[0].id),
                    action=action,
                    resource_kind=resource,
                    resource_id="1",
                    outcome=outcome,
                    reason_code=reason,
                )
            )
            with pytest.raises(IntegrityError) as exc:
                await session.flush()
            assert exc.value.orig.sqlstate == "23514"
