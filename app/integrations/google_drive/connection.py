"""Drive authorization and one personal My Drive slot per workspace."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx
from itsdangerous import BadData, URLSafeTimedSerializer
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
from .api import validate_create

PROVIDER_ID = "google_drive"
_METHOD = "oauth2"
_SLOT = "my_drive"
_CALLBACK = "/settings/oauth/google_drive/callback"
_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_MAX_SELECTIONS = 50
_ACCESS_LEVEL = {"list": 0, "read": 1, "read_write": 2}
_READ_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
_WRITE_SCOPE = "https://www.googleapis.com/auth/drive.file"
_GRANT_SCOPES = {"list": SCOPE, "read": _READ_SCOPE, "read_write": f"{_READ_SCOPE} {_WRITE_SCOPE}"}
_SCOPE_ACCESS = {scope: access for access, scope in _GRANT_SCOPES.items()}
_CONFIRM_TTL_SECONDS = 300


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


def _selected(row, folder_id: str) -> dict:
    validate_folder_id(folder_id)
    for folder in row.config.get("selected_folders", []):
        if folder["id"] == folder_id:
            return folder
    raise DriveError("drive_invalid_folder")


def _with_access(row, folder_id: str, access: str) -> list[dict]:
    if access not in _ACCESS_LEVEL:
        raise DriveError("drive_invalid_access")
    _selected(row, folder_id)
    return [
        {**folder, "access": access} if folder["id"] == folder_id else folder
        for folder in row.config.get("selected_folders", [])
    ]


def _scope_for(folders: list[dict]) -> str:
    maximum = max((folder.get("access", "list") for folder in folders), key=_ACCESS_LEVEL.__getitem__, default="list")
    return _GRANT_SCOPES[maximum]


def _grant_access(row) -> str:
    return _SCOPE_ACCESS.get(row.config.get("drive_scope", SCOPE), "list")


def _check_revision(row, revision: str) -> None:
    if not revision or revision != _epoch(row):
        raise DriveError("oauth_stale_grant")


def _save_selections(row, folders: list[dict]) -> dict:
    row.config = {**row.config, "selected_folders": folders, "grant_revision": secrets.token_hex(16)}
    return {"selected_folders": folders, "revision": _epoch(row)}


def require_access(row, folder_id, required):
    access = _selected(row, folder_id).get("access", "list")
    if _ACCESS_LEVEL.get(access, -1) < _ACCESS_LEVEL[required]:
        raise DriveError("drive_access_denied")
    if _ACCESS_LEVEL[_grant_access(row)] < _ACCESS_LEVEL[required]:
        raise DriveError("oauth_scope_required")


def task_folders(row) -> dict[str, dict]:
    """Stable IDs, never mutable paths or the whole-drive alias."""
    root = validate_folder_id(row.config.get("root_id"))
    folders = row.config.get("selected_folders")
    if (
        not _epoch(row)
        or not isinstance(folders, list)
        or len(folders) > _MAX_SELECTIONS
        or row.config.get("drive_scope", SCOPE) not in _SCOPE_ACCESS
    ):
        raise DriveError("drive_invalid_folder")
    result = {}
    for item in folders:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
            raise DriveError("drive_invalid_folder")
        key = validate_folder_id(item.get("id"))
        if key == root or key in result or item.get("access", "list") not in _ACCESS_LEVEL:
            raise DriveError("drive_invalid_folder")
        result[key] = item
    return result


async def task_grant(session, tenant_id, actor_id, connection_id):
    """Resolve the Settings slot under its own authority, not the generic credential manager."""
    from app.integrations.task_resource_pins import WorkspaceAccountPin
    from app.services.tenancy.service_plan_policy import ServicePlanPolicyError, resolve_holder_context

    if not google_drive_configured():
        raise DriveError("oauth_unconfigured")
    await _authorize_drive(session, tenant_id, actor_id)
    if settings.USER_SERVICE_PLANS_ENABLED:
        try:
            holder = await resolve_holder_context(session, tenant_id, actor_id)
        except ServicePlanPolicyError:
            raise DriveError("connection_denied") from None
        plan = (holder.plan_holder_user_id, holder.plan_code, holder.plan_policy_version)
    else:
        tenant = await session.get(Tenant, tenant_id, populate_existing=True)
        if (
            not tenant
            or not tenant.is_active
            or tenant.plan not in Tenant.PLAN_LIMITS
            or (tenant.plan_expires_at and tenant.plan_expires_at <= datetime.now(timezone.utc))
        ):
            raise DriveError("connection_denied")
        plan = tenant.plan
    row = await _slot(session, tenant_id, actor_id)
    if (
        not row
        or row.id != connection_id
        or row.platform != PROVIDER_ID
        or not row.is_active
        or row.schema_version != CATALOG_VERSION
        or not isinstance(row.config, dict)
    ):
        raise DriveError("connection_denied")
    if row.state != "verified":
        raise DriveError("oauth_reauth_required")
    folders = task_folders(row)
    pin = WorkspaceAccountPin.from_connection(row, grant=(row.config["root_id"], _epoch(row), plan))
    return row, pin, folders


def _create_confirmation(intent: list, *, generated_id: str = "", supplied: str = "") -> str:
    signer = URLSafeTimedSerializer(settings.SECRET_KEY, salt="google-drive-create-v1")
    digest = hashlib.sha256(json.dumps(intent, ensure_ascii=True).encode("ascii")).hexdigest()
    if generated_id:
        return signer.dumps([generated_id, digest])
    try:
        if 0 < len(supplied) <= 1024:
            file_id, actual = signer.loads(supplied, max_age=_CONFIRM_TTL_SECONDS)
            if isinstance(file_id, str) and isinstance(actual, str) and secrets.compare_digest(digest, actual):
                return file_id
    except (BadData, TypeError, ValueError):
        pass
    raise DriveError("drive_confirmation_required")


def _parse_grant(payload: dict, *, scope: str = SCOPE, previous_refresh: str = "") -> tuple[str, str, int]:
    granted_scope = payload.get("scope", scope if previous_refresh else "")
    if not isinstance(granted_scope, str) or sorted(granted_scope.split()) != sorted(scope.split()):
        raise DriveError("oauth_scope_mismatch")
    lifetime = payload.get("expires_in")
    if (
        str(payload.get("token_type", "")).lower() != "bearer"
        or type(lifetime) is not int
        or not 1 <= lifetime <= 86400
    ):
        raise DriveError("oauth_exchange_failed")
    return bearer(payload.get("access_token")), bearer(payload.get("refresh_token", previous_refresh)), lifetime


def _store(secret_row, access: str, refresh: str, lifetime: int, client_id: str, scope: str) -> None:
    secret_row.secret_encrypted = encode_secret_bundle(
        access_token=access,
        refresh_token=refresh,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=lifetime),
        scope=scope,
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

    async def start(
        self,
        *,
        tenant_id: int,
        actor_id: int,
        browser_session_id: str,
        revision: str = "",
        folder_id: str = "",
        access: str = "",
    ) -> str:
        client_id, _, redirect_uri = _client_config()
        if not browser_session_id:
            raise DriveError("connection_denied")
        async with async_session_maker() as session, session.begin():
            await _authorize_drive(session, tenant_id, actor_id)
            row = await _slot(session, tenant_id, actor_id)
            folders = row.config.get("selected_folders", []) if row is not None and row.is_active else []
            setup = PROVIDER_ID
            if revision or folder_id or access:
                _check_revision(row, revision)
                if not row.is_active or not folder_id or access not in {"read", "read_write"}:
                    raise DriveError("drive_invalid_access")
                folders = _with_access(row, folder_id, access)
                setup = f"{PROVIDER_ID}:{folder_id}:{access}"
            scope = _scope_for(folders)
            pending = self._states.issue(
                tenant_id=tenant_id,
                actor_user_id=actor_id,
                provider_id=PROVIDER_ID,
                connection_id=row.id if row else None,
                redirect_uri=redirect_uri,
                browser_session_id=browser_session_id,
                setup=(setup, _epoch(row)),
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
                    "scope": scope,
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
                if (row.id if row else None) != pending.connection_id or not pending.setup:
                    raise DriveError("oauth_state_invalid")
                setup, epoch = pending.setup
                if epoch != _epoch(row):
                    raise DriveError("oauth_state_invalid")
                if cancelled:
                    return
                selections = row.config.get("selected_folders", []) if row is not None and row.is_active else []
                if setup != PROVIDER_ID:
                    provider, folder_id, access_mode = setup.split(":")
                    if provider != PROVIDER_ID or row is None or not row.is_active:
                        raise DriveError("oauth_state_invalid")
                    selections = _with_access(row, folder_id, access_mode)
                scope = _scope_for(selections)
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
                access, refresh, lifetime = _parse_grant(payload, scope=scope)
                root_id = await DriveMetadata(access).root()
                if row is not None and row.is_active:
                    if row.config.get("root_id") != root_id:
                        raise DriveError("oauth_account_mismatch")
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
                    "drive_scope": scope,
                }
                row.is_active = True
                row.state, row.check_code = "verified", "drive_metadata_authorized"
                row.checked_at = datetime.now(timezone.utc)
                await session.flush()
                secret_row = await session.get(WorkspaceConnectionSecret, row.id)
                if secret_row is None:
                    secret_row = WorkspaceConnectionSecret(connection_id=row.id)
                    session.add(secret_row)
                _store(secret_row, access, refresh, lifetime, client_id, scope)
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
                "grant_access": _grant_access(row) if connected else "list",
            }

    async def browse(
        self, *, tenant_id: int, actor_id: int, revision: str, parent_id: str = "", page_token: str = ""
    ) -> dict:
        async with self._with_api(tenant_id, actor_id, revision) as (_, api, root_id):
            return await api.browse(root_id, parent_id, page_token)

    async def select(self, *, tenant_id: int, actor_id: int, revision: str, folder_id: str) -> dict:
        async with self._with_api(tenant_id, actor_id, revision) as (row, api, root_id):
            item = await api.selected_folder(root_id, folder_id)
            selections = {folder["id"]: folder for folder in row.config.get("selected_folders", [])}
            item["access"] = selections.get(item["id"], {}).get("access", "list")
            selections[item["id"]] = item
            if len(selections) > _MAX_SELECTIONS:
                raise DriveError("drive_too_many_folders")
            return _save_selections(row, list(selections.values()))

    async def access(self, *, tenant_id: int, actor_id: int, revision: str, folder_id: str, access: str) -> dict:
        async with async_session_maker() as session, session.begin():
            await _authorize_drive(session, tenant_id, actor_id)
            row = await _slot(session, tenant_id, actor_id)
            _check_revision(row, revision)
            if row is None or not row.is_active:
                raise DriveError("connection_denied")
            previous = _selected(row, folder_id).get("access", "list")
            folders = _with_access(row, folder_id, access)
            if _ACCESS_LEVEL[access] > _ACCESS_LEVEL[previous]:
                if row.state != "verified":
                    raise DriveError("oauth_reauth_required")
                if _ACCESS_LEVEL[access] > _ACCESS_LEVEL[_grant_access(row)]:
                    raise DriveError("oauth_scope_required")
            return _save_selections(row, folders)

    async def files(
        self, *, tenant_id: int, actor_id: int, revision: str, folder_id: str, page_token: str = ""
    ) -> dict:
        async with self._with_api(tenant_id, actor_id, revision, folder_id=folder_id) as (_, api, root_id):
            return await api.files(root_id, folder_id, page_token)

    async def read(self, *, tenant_id: int, actor_id: int, revision: str, folder_id: str, file_id: str) -> dict:
        async with self._with_api(tenant_id, actor_id, revision, folder_id=folder_id, required="read") as (
            _,
            api,
            root_id,
        ):
            return await api.read_text(root_id, folder_id, file_id)

    async def prepare_create(
        self,
        *,
        tenant_id: int,
        actor_id: int,
        revision: str,
        folder_id: str,
        name: str,
        text: str,
        browser_session_id: str,
    ) -> dict:
        validate_create(name, text)
        async with self._with_api(tenant_id, actor_id, revision, folder_id=folder_id, required="read_write") as (
            row,
            api,
            root_id,
        ):
            generated_id = await api.prepare_create(root_id, folder_id, name, text)
            intent = [tenant_id, actor_id, row.id, revision, root_id, folder_id, browser_session_id, name, text]
            return {"confirmation": _create_confirmation(intent, generated_id=generated_id), "name": name}

    async def create(
        self,
        *,
        tenant_id: int,
        actor_id: int,
        revision: str,
        folder_id: str,
        name: str,
        text: str,
        browser_session_id: str,
        confirmation: str,
    ) -> dict:
        validate_create(name, text)
        async with self._with_api(tenant_id, actor_id, revision, folder_id=folder_id, required="read_write") as (
            row,
            api,
            root_id,
        ):
            intent = [tenant_id, actor_id, row.id, revision, root_id, folder_id, browser_session_id, name, text]
            generated_id = _create_confirmation(intent, supplied=confirmation)
            return await api.create_text(root_id, folder_id, name, text, generated_id)

    @asynccontextmanager
    async def _with_api(
        self,
        tenant_id: int,
        actor_id: int,
        revision: str,
        *,
        folder_id: str | None = None,
        required: str = "list",
    ):
        error = None
        async with async_session_maker() as session, session.begin():
            await _authorize_drive(session, tenant_id, actor_id)
            row = await _slot(session, tenant_id, actor_id)
            _check_revision(row, revision)
            try:
                async with self.locked_api(session, row, folder_id=folder_id, required=required) as result:
                    yield result
            except DriveError as exc:
                error = exc
        if error is not None:
            raise error

    @asynccontextmanager
    async def locked_api(self, session, row, *, folder_id, required):
        """Use only under an authorized slot lock, inside the caller's transaction."""
        client_id, client_secret, _ = _client_config()
        if row is None or not row.is_active or row.state != "verified":
            raise DriveError("oauth_reauth_required")
        if folder_id is not None:
            require_access(row, folder_id, required)
        secret_row = await session.get(WorkspaceConnectionSecret, row.id)
        root_id = row.config.get("root_id")
        try:
            scope = row.config.get("drive_scope", SCOPE)
            access_token = await self._access(secret_row, client_id, client_secret, root_id, scope)
            yield row, DriveMetadata(access_token), root_id
        except DriveError as exc:
            if exc.code in {"oauth_reauth_required", "oauth_scope_mismatch", "oauth_account_mismatch"}:
                row.state, row.check_code = "reauth", "drive_reauth_required"
                row.checked_at = datetime.now(timezone.utc)
                if secret_row is not None:
                    secret_row.secret_encrypted = ""
            raise

    async def _access(self, secret_row, client_id: str, client_secret: str, root_id: str, scope: str) -> str:
        try:
            bundle = decode_secret_bundle(secret_row.secret_encrypted if secret_row else "")
            if (
                scope not in _SCOPE_ACCESS
                or bundle.get("scope") != scope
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
        access, refresh, lifetime = _parse_grant(payload, scope=scope, previous_refresh=refresh)
        if await DriveMetadata(access).root() != root_id:
            raise DriveError("oauth_account_mismatch")
        _store(secret_row, access, refresh, lifetime, client_id, scope)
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
            return _save_selections(row, remaining)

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
