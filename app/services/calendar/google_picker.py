"""Temporary read-only Google grant. Only a confirmed list entry becomes a connection."""

from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from uuid import uuid4

import httpx
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.integrations.calendar.google import GoogleCalendar
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.oauth.google_origin import google_origin
from app.integrations.oauth.network import OAuthNetworkError, post_oauth_form
from app.integrations.oauth.service import (
    OAuthFlowError,
    _authorize_member,
    decode_secret_bundle,
    encode_secret_bundle,
    resolve_client_credentials,
    resolve_oauth_method,
)
from app.integrations.oauth.state import OAuthStateError, OAuthStateStore
from app.models import ActionAuditEvent, WorkspaceConnection, WorkspaceConnectionSecret
from app.services.calendar import yandex_picker as picker
from app.services.calendar.contracts import CalendarError
from app.services.calendar.service import calendar_service
from app.services.connections.visibility import provider_allowed
from app.services.planner.tasks import planner_service
from app.types import ActionType

PROVIDER = "google_calendar"
METHOD = "oauth2_readonly"
PREFIX = "gcal."
_states = OAuthStateStore()


def binding(tenant_id, actor_id, session_id):
    if not isinstance(session_id, str) or not session_id:
        raise OAuthFlowError("invalid_state")
    # Keep the two providers' single-use handles in distinct namespaces.
    return dict(tenant_id=tenant_id, actor_id=actor_id, session_id=PREFIX + session_id)


def _client():
    method = resolve_oauth_method(PROVIDER, METHOD)
    client, secret = resolve_client_credentials(method, PROVIDER)
    origin = google_origin(settings.PUBLIC_BASE_URL)
    if not origin:
        raise OAuthFlowError("oauth_client_not_configured")
    return method, client, secret, origin + "/settings/oauth/google_calendar/callback"


async def _authorize(db, tenant_id, actor_id):
    identity = await planner_service._actor(db, ActionType.CREATE, member_channel="web")
    if identity[:2] != (tenant_id, actor_id) or not await provider_allowed(db, actor_id, PROVIDER):
        raise OAuthFlowError("connection_denied")
    await _authorize_member(db, tenant_id, actor_id)
    return identity


async def start(tenant_id, actor_id, session_id):
    scope = binding(tenant_id, actor_id, session_id)
    method, client, _, redirect = _client()
    async with async_session_maker() as db, db.begin():
        await _authorize(db, tenant_id, actor_id)
    picker.clear(**scope)
    pending = _states.issue(
        tenant_id=tenant_id,
        actor_user_id=actor_id,
        provider_id=PROVIDER,
        connection_id=None,
        redirect_uri=redirect,
        browser_session_id=session_id,
        client_id=client,
        setup=("choose", ""),
    )
    return (
        method.authorize_url
        + "&"
        + urlencode(
            {
                "client_id": client,
                "redirect_uri": redirect,
                "state": PREFIX + pending.state_token,
                "response_type": "code",
                "code_challenge": pending.code_challenge,
                "code_challenge_method": "S256",
                "scope": " ".join(method.scopes),
                "include_granted_scopes": "false",
            }
        )
    )


async def complete(tenant_id, actor_id, session_id, *, state, code, error, from_sources):
    scope = binding(tenant_id, actor_id, session_id)
    try:
        pending = _states.consume(
            state.removeprefix(PREFIX),
            tenant_id=tenant_id,
            actor_user_id=actor_id,
            provider_id=PROVIDER,
            browser_session_id=session_id,
        )
    except OAuthStateError:
        raise OAuthFlowError("invalid_state") from None
    method, client, secret, redirect = _client()
    if error or not code or len(code) > 4096 or pending.client_id != client or pending.redirect_uri != redirect:
        raise OAuthFlowError("invalid_state")
    async with async_session_maker() as db, db.begin():
        await _authorize(db, tenant_id, actor_id)
    try:
        status, data = await post_oauth_form(
            method.token_url,
            {
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": pending.code_verifier,
                "client_id": client,
                "client_secret": secret,
                "redirect_uri": redirect,
            },
            allowed_hosts=method.allowed_hosts,
        )
    except (httpx.HTTPError, OAuthNetworkError, TimeoutError):
        raise OAuthFlowError("oauth_exchange_failed") from None
    access, refresh, life = data.get("access_token"), data.get("refresh_token"), data.get("expires_in")
    if (
        status != 200
        or str(data.get("token_type")).lower() != "bearer"
        or type(life) is not int
        or not 0 < life <= 86400
        or not all(
            isinstance(t, str) and 0 < len(t) <= 4096 and t.isascii() and t.isprintable() and " " not in t
            for t in (access, refresh)
        )
    ):
        raise OAuthFlowError("oauth_exchange_failed")
    if not isinstance(data.get("scope"), str) or set(data["scope"].split()) != set(method.scopes):
        raise OAuthFlowError("calendar_scope_mismatch")
    encrypted = encode_secret_bundle(
        access_token=access,
        refresh_token=refresh,
        scope=data["scope"],
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=life),
    )
    calendars = await GoogleCalendar(access, "primary").discover()
    picker.offer(
        picker.CalendarGrant(
            **scope, client_id=client, encrypted_bundle=encrypted, calendars=calendars, from_sources=from_sources
        )
    )


async def save(grant, index):
    if not 0 <= index < len(grant.calendars) or grant.client_id != _client()[1] or grant.write_consent:
        raise CalendarError("invalid_calendar_selection")
    calendar_id, label = grant.calendars[index]
    async with async_session_maker() as db, db.begin():
        identity = await _authorize(db, grant.tenant_id, grant.actor_id)
        bundle = decode_secret_bundle(grant.encrypted_bundle)
        adapter = GoogleCalendar(bundle["access_token"], calendar_id)
        primary, _ = await adapter.verify_access(write=False)
        rows = await db.scalars(
            select(WorkspaceConnection)
            .where(
                WorkspaceConnection.tenant_id == grant.tenant_id,
                WorkspaceConnection.owner_user_id == grant.actor_id,
                WorkspaceConnection.provider_id == PROVIDER,
                WorkspaceConnection.is_active.is_(True),
            )
            .with_for_update()
        )
        for existing in rows:
            config = existing.config
            if config.get("google_primary") == primary and config.get("calendar_id") == calendar_id:
                raise CalendarError("calendar_already_connected")
        row = WorkspaceConnection(
            tenant_id=grant.tenant_id,
            owner_user_id=grant.actor_id,
            platform="calendar",
            provider_id=PROVIDER,
            auth_method=METHOD,
            schema_version=CATALOG_VERSION,
            label=label[:100],
            account_key="calendar:" + uuid4().hex,
            is_active=True,
            state="verified",
            check_code="oauth_authorized",
            checked_at=datetime.now(timezone.utc),
            config={
                "calendar_id": calendar_id,
                "google_primary": primary,
                "read_only": True,
                "write_consent": False,
                "consented_by": grant.actor_id,
            },
        )
        db.add(row)
        await db.flush()
        db.add(WorkspaceConnectionSecret(connection_id=row.id, secret_encrypted=grant.encrypted_bundle))
        await calendar_service._choice(db, identity)
        await ActionAuditEvent.objects.record_success(
            session=db,
            actor_kind="user",
            actor_id=grant.actor_id,
            action="connector.authorize",
            resource_kind="connection",
            resource_id=row.id,
        )
