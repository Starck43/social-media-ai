"""Settings-only Drive authorization and one personal My Drive slot per workspace."""

from __future__ import annotations

import asyncio
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import is_bypass
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.catalog.task_capabilities import connector_product_capabilities
from app.integrations.oauth.google_origin import google_origin
from app.integrations.oauth.network import OAuthNetworkError, post_oauth_form
from app.integrations.oauth.service import OAuthFlowError, decode_secret_bundle, encode_secret_bundle
from app.integrations.oauth.state import OAuthStateError, OAuthStateStore
from app.models.integrations.connection import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize
from app.models.tenancy.tenant import Tenant
from app.services.connections.visibility import provider_allowed
from app.services.tenancy.entitlements import decide
from app.utils.crypto import _fernet

from .api import SCOPE, DriveError, DriveMetadata, bearer
from .api import folder_id as validate_folder_id

PROVIDER_ID = "google_drive"
_METHOD = "oauth2"
_SLOT = "my_drive"
_CALLBACK = "/settings/oauth/google_drive/callback"
_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_MAX_SELECTIONS = 50


def _client_config() -> tuple[str, str, str]:
    client_id = settings.GOOGLE_DRIVE_CLIENT_ID.strip()
    client_secret = settings.GOOGLE_DRIVE_CLIENT_SECRET.get_secret_value().strip()
    origin = google_origin(settings.PUBLIC_BASE_URL, gmail=True)
    if (
        not origin
        or not client_id
        or not client_secret
        or client_id
        in {
            settings.GOOGLE_AUTH_CLIENT_ID.strip(),
            settings.GOOGLE_CALENDAR_CLIENT_ID.strip(),
            settings.GMAIL_API_CLIENT_ID.strip(),
        }
    ):
        raise DriveError("oauth_unconfigured")
    try:
        _fernet()
    except RuntimeError:
        raise DriveError("oauth_unconfigured") from None
    return client_id, client_secret, origin + _CALLBACK


def google_drive_configured() -> bool:
    try:
        _client_config()
    except DriveError:
        return False
    return True


async def _authorize_drive(session, tenant_id: int, actor_id: int, *, removal: bool = False) -> None:
    try:
        if is_bypass():
            raise ConnectionDenied()
        await _authorize(session, tenant_id, actor_id, write=True, require_source_view=not removal)
    except ConnectionDenied:
        raise DriveError("connection_denied") from None
    if not await provider_allowed(session, actor_id, PROVIDER_ID):
        raise DriveError("connection_denied")
    required = connector_product_capabilities(PROVIDER_ID)
    if required and not removal:
        tenant = await session.get(Tenant, tenant_id)
        if not decide(tenant, required).allowed:
            raise DriveError("connection_denied")


async def _slot(session, tenant_id: int, actor_id: int, *, lock: bool = True):
    query = select(WorkspaceConnection).where(
        WorkspaceConnection.tenant_id == tenant_id,
        WorkspaceConnection.owner_user_id == actor_id,
        WorkspaceConnection.provider_id == PROVIDER_ID,
        WorkspaceConnection.auth_method == _METHOD,
        WorkspaceConnection.account_key == _SLOT,
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await session.execute(query)).scalar_one_or_none()


def _epoch(row) -> str:
    return str(row.config.get("grant_revision", "")) if row is not None else ""


def _parse_grant(payload: dict, *, previous_refresh: str = "") -> tuple[str, str, int]:
    scope = payload.get("scope", SCOPE if previous_refresh else "")
    if not isinstance(scope, str) or scope.split() != [SCOPE]:
        raise DriveError("oauth_scope_mismatch")
    lifetime = payload.get("expires_in")
    if (
        str(payload.get("token_type", "")).lower() != "bearer"
        or type(lifetime) is not int
        or not 1 <= lifetime <= 86400
    ):
        raise DriveError("oauth_exchange_failed")
    return bearer(payload.get("access_token")), bearer(payload.get("refresh_token", previous_refresh)), lifetime


def _store(secret_row, access: str, refresh: str, lifetime: int, client_id: str) -> None:
    secret_row.secret_encrypted = encode_secret_bundle(
        access_token=access,
        refresh_token=refresh,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=lifetime),
        scope=SCOPE,
        client_id=client_id,
    )


async def _token_request(values: dict[str, str]) -> tuple[int, dict]:
    try:
        async with asyncio.timeout(10), httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
            return await post_oauth_form(
                _TOKEN_URL, values, allowed_hosts=("oauth2.googleapis.com",), http_client=client
            )
    except (OAuthNetworkError, httpx.HTTPError, TimeoutError):
        raise DriveError("google_unavailable") from None


class GoogleDriveConnection:
    def __init__(self, state_store: OAuthStateStore | None = None):
        self._states = state_store or OAuthStateStore()

    async def start(self, *, tenant_id: int, actor_id: int, browser_session_id: str) -> str:
        client_id, _, redirect_uri = _client_config()
        if not browser_session_id:
            raise DriveError("connection_denied")
        async with async_session_maker() as session, session.begin():
            await _authorize_drive(session, tenant_id, actor_id)
            row = await _slot(session, tenant_id, actor_id)
            pending = self._states.issue(
                tenant_id=tenant_id,
                actor_user_id=actor_id,
                provider_id=PROVIDER_ID,
                connection_id=row.id if row else None,
                redirect_uri=redirect_uri,
                browser_session_id=browser_session_id,
                setup=(PROVIDER_ID, _epoch(row)),
                client_id=client_id,
            )
        return (
            _AUTHORIZE_URL
            + "?"
            + urlencode(
                {
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "state": pending.state_token,
                    "code_challenge": pending.code_challenge,
                    "code_challenge_method": "S256",
                    "scope": SCOPE,
                    "access_type": "offline",
                    "prompt": "consent select_account",
                    "include_granted_scopes": "false",
                }
            )
        )

    async def callback(
        self, *, tenant_id: int, actor_id: int, browser_session_id: str, state: str, code: str, cancelled: bool = False
    ) -> None:
        client_id, client_secret, redirect_uri = _client_config()
        if not browser_session_id:
            raise DriveError("connection_denied")
        try:
            pending = self._states.consume(
                state,
                tenant_id=tenant_id,
                actor_user_id=actor_id,
                provider_id=PROVIDER_ID,
                browser_session_id=browser_session_id,
            )
        except OAuthStateError:
            raise DriveError("oauth_state_invalid") from None
        if pending.redirect_uri != redirect_uri or pending.client_id != client_id or not pending.code_verifier:
            raise DriveError("oauth_state_invalid")
        try:
            async with async_session_maker() as session, session.begin():
                await _authorize_drive(session, tenant_id, actor_id)
                row = await _slot(session, tenant_id, actor_id)
                if (row.id if row else None) != pending.connection_id or pending.setup != (PROVIDER_ID, _epoch(row)):
                    raise DriveError("oauth_state_invalid")
                if cancelled:
                    return
                if not code or len(code) > 4096 or any(not 33 <= ord(char) <= 126 for char in code):
                    raise DriveError("oauth_exchange_failed")
                status, payload = await _token_request(
                    {
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": redirect_uri,
                        "code_verifier": pending.code_verifier,
                        "client_id": client_id,
                        "client_secret": client_secret,
                    }
                )
                if status != 200:
                    raise DriveError("oauth_exchange_failed")
                access, refresh, lifetime = _parse_grant(payload)
                root_id = await DriveMetadata(access).root()
                selections = []
                if row is not None and row.is_active:
                    if row.config.get("root_id") != root_id:
                        raise DriveError("oauth_account_mismatch")
                    selections = row.config.get("selected_folders", [])
                if row is None:
                    row = WorkspaceConnection(
                        tenant_id=tenant_id,
                        owner_user_id=actor_id,
                        platform=PROVIDER_ID,
                        provider_id=PROVIDER_ID,
                        auth_method=_METHOD,
                        schema_version=CATALOG_VERSION,
                        label="Google Drive",
                        account_key=_SLOT,
                    )
                    session.add(row)
                row.config = {
                    "root_id": root_id,
                    "selected_folders": selections,
                    "grant_revision": secrets.token_hex(16),
                }
                row.is_active = True
                row.state, row.check_code = "verified", "drive_metadata_authorized"
                row.checked_at = datetime.now(timezone.utc)
                await session.flush()
                secret_row = await session.get(WorkspaceConnectionSecret, row.id)
                if secret_row is None:
                    secret_row = WorkspaceConnectionSecret(connection_id=row.id)
                    session.add(secret_row)
                _store(secret_row, access, refresh, lifetime, client_id)
        except IntegrityError:
            raise DriveError("oauth_state_invalid") from None

    async def summary(self, *, tenant_id: int, actor_id: int) -> dict:
        async with async_session_maker() as session, session.begin():
            await _authorize_drive(session, tenant_id, actor_id, removal=True)
            row = await _slot(session, tenant_id, actor_id, lock=False)
            connected = bool(row and row.is_active)
            return {
                "connected": connected,
                "revision": _epoch(row) if connected else "",
                "reauth": connected and row.state != "verified",
                "selected_folders": row.config.get("selected_folders", []) if connected else [],
            }

    async def browse(
        self, *, tenant_id: int, actor_id: int, revision: str, parent_id: str = "", page_token: str = ""
    ) -> dict:
        return await self._with_metadata(tenant_id, actor_id, revision, parent_id=parent_id, page_token=page_token)

    async def select(self, *, tenant_id: int, actor_id: int, revision: str, folder_id: str) -> dict:
        return await self._with_metadata(tenant_id, actor_id, revision, selection_id=folder_id)

    async def _with_metadata(
        self,
        tenant_id: int,
        actor_id: int,
        revision: str,
        *,
        parent_id: str = "",
        page_token: str = "",
        selection_id: str | None = None,
    ) -> dict:
        client_id, client_secret, _ = _client_config()
        error = None
        async with async_session_maker() as session, session.begin():
            await _authorize_drive(session, tenant_id, actor_id)
            row = await _slot(session, tenant_id, actor_id)
            if not revision or revision != _epoch(row):
                raise DriveError("oauth_stale_grant")
            if row is None or not row.is_active or row.state != "verified":
                raise DriveError("oauth_reauth_required")
            secret_row = await session.get(WorkspaceConnectionSecret, row.id)
            root_id = row.config.get("root_id")
            try:
                access = await self._access(secret_row, client_id, client_secret, root_id)
                api = DriveMetadata(access)
                if selection_id is None:
                    return await api.browse(root_id, parent_id, page_token)
                item = await api.selected_folder(root_id, selection_id)
                selections = {folder["id"]: folder for folder in row.config.get("selected_folders", [])}
                selections[item["id"]] = item
                if len(selections) > _MAX_SELECTIONS:
                    raise DriveError("drive_too_many_folders")
                selected_folders = list(selections.values())
                row.config = {**row.config, "selected_folders": selected_folders}
                return {"selected_folders": selected_folders}
            except DriveError as exc:
                if exc.code in {"oauth_reauth_required", "oauth_scope_mismatch", "oauth_account_mismatch"}:
                    row.state, row.check_code = "reauth", "drive_reauth_required"
                    row.checked_at = datetime.now(timezone.utc)
                    if secret_row is not None:
                        secret_row.secret_encrypted = ""
                error = exc
        raise error

    async def _access(self, secret_row, client_id: str, client_secret: str, root_id: str) -> str:
        try:
            bundle = decode_secret_bundle(secret_row.secret_encrypted if secret_row else "")
            if (
                bundle.get("scope") != SCOPE
                or bundle.get("token_type") != "Bearer"
                or bundle.get("client_id") != client_id
            ):
                raise ValueError
            access = bearer(bundle.get("access_token"))
            expiry = datetime.fromisoformat(bundle["expires_at"])
            refresh = bearer(bundle.get("refresh_token"))
            if expiry > datetime.now(timezone.utc) + timedelta(seconds=120):
                return access
        except (OAuthFlowError, DriveError, KeyError, TypeError, ValueError):
            raise DriveError("oauth_reauth_required") from None
        status, payload = await _token_request(
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": client_id,
                "client_secret": client_secret,
            }
        )
        if status in (400, 401) and payload.get("error") in {"invalid_grant", "unauthorized_client", "invalid_client"}:
            raise DriveError("oauth_reauth_required")
        if status != 200:
            raise DriveError("oauth_refresh_failed")
        access, refresh, lifetime = _parse_grant(payload, previous_refresh=refresh)
        if await DriveMetadata(access).root() != root_id:
            raise DriveError("oauth_account_mismatch")
        _store(secret_row, access, refresh, lifetime, client_id)
        return access

    async def remove(self, *, tenant_id: int, actor_id: int, revision: str, folder_id: str) -> dict:
        validate_folder_id(folder_id)
        async with async_session_maker() as session, session.begin():
            await _authorize_drive(session, tenant_id, actor_id, removal=True)
            row = await _slot(session, tenant_id, actor_id)
            if not revision or revision != _epoch(row):
                raise DriveError("oauth_stale_grant")
            if row is None or not row.is_active:
                raise DriveError("connection_denied")
            folders = row.config.get("selected_folders", [])
            remaining = [folder for folder in folders if folder["id"] != folder_id]
            if len(remaining) == len(folders):
                raise DriveError("drive_invalid_folder")
            row.config = {**row.config, "selected_folders": remaining}
            return {"selected_folders": remaining}

    async def disconnect(self, *, tenant_id: int, actor_id: int, revision: str) -> dict:
        async with async_session_maker() as session, session.begin():
            await _authorize_drive(session, tenant_id, actor_id, removal=True)
            row = await _slot(session, tenant_id, actor_id)
            if not revision or revision != _epoch(row):
                raise DriveError("oauth_stale_grant")
            if row is None or not row.is_active:
                raise DriveError("connection_denied")
            # Provider-wide revocation could revoke this account's grant in another workspace.
            secret_row = await session.get(WorkspaceConnectionSecret, row.id)
            if secret_row is not None:
                secret_row.secret_encrypted = ""
            row.config = {"grant_revision": secrets.token_hex(16)}
            row.is_active, row.state = False, "disabled"
            row.checked_at, row.check_code = None, None
            return {}


google_drive_connection = GoogleDriveConnection()
