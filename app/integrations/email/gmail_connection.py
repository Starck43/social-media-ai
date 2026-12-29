"""Personal Settings-only Google metadata grant, separate from the IMAP provider."""

from __future__ import annotations

import asyncio
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import is_bypass
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.catalog.task_capabilities import connector_product_capabilities
from app.integrations.email.gmail_api import GMAIL_SCOPE, GmailAPIError, read_gmail_headers, verify_gmail_account
from app.integrations.oauth.network import OAuthNetworkError, post_oauth_form
from app.integrations.oauth.service import OAuthFlowError, decode_secret_bundle, encode_secret_bundle
from app.integrations.oauth.state import OAuthStateError, OAuthStateStore
from app.models.integrations.connection import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize
from app.models.tenancy.tenant import Tenant
from app.services.tenancy.entitlements import decide
from app.utils.crypto import _fernet

PROVIDER_ID = "gmail_api"
METHOD = "oauth2_metadata"
SLOT = "primary"
CALLBACK_PATH = "/settings/oauth/gmail/callback"
AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_HOSTS = ("oauth2.googleapis.com",)


class GmailConnectionError(RuntimeError):
    """A deliberately value-safe error for a Gmail Settings action."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _client_config() -> tuple[str, str, str]:
    client_id = settings.GMAIL_API_CLIENT_ID.strip()
    client_secret = settings.GMAIL_API_CLIENT_SECRET.get_secret_value().strip()
    try:
        origin = urlsplit(settings.PUBLIC_BASE_URL.strip())
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.username is not None
            or origin.password is not None
            or origin.path not in ("", "/")
            or origin.query
            or origin.fragment
            or origin.port not in (None, 443)
        ):
            raise ValueError()
    except ValueError:
        raise GmailConnectionError("oauth_unconfigured") from None
    if (
        not settings.GMAIL_API_ENABLED
        or not client_id
        or not client_secret
        or client_id == settings.GOOGLE_CALENDAR_CLIENT_ID.strip()
    ):
        raise GmailConnectionError("oauth_unconfigured")
    try:
        _fernet()
    except RuntimeError:
        raise GmailConnectionError("oauth_unconfigured") from None
    return client_id, client_secret, f"https://{origin.netloc}{CALLBACK_PATH}"


def gmail_configured() -> bool:
    try:
        _client_config()
    except GmailConnectionError:
        return False
    return True


async def _authorize_personal(session, tenant_id, actor_id, *, removal=False):
    try:
        if is_bypass():
            raise ConnectionDenied()
        await _authorize(session, tenant_id, actor_id, write=True, require_source_view=not removal)
    except ConnectionDenied:
        raise GmailConnectionError("connection_denied") from None
    if not removal:
        tenant = await session.get(Tenant, tenant_id)
        if not decide(tenant, connector_product_capabilities("email")).allowed:
            raise GmailConnectionError("connection_denied")


async def _locked_slot(session, tenant_id, actor_id):
    return (
        await session.execute(
            select(WorkspaceConnection)
            .where(
                WorkspaceConnection.tenant_id == tenant_id,
                WorkspaceConnection.owner_user_id == actor_id,
                WorkspaceConnection.provider_id == PROVIDER_ID,
                WorkspaceConnection.auth_method == METHOD,
                WorkspaceConnection.account_key == SLOT,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


def _epoch(row) -> str:
    if row is None:
        return ""
    return str(row.config.get("grant_revision") or "")


def _token(value) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 4096:
        raise GmailConnectionError("oauth_exchange_failed")
    if any(not 33 <= ord(character) <= 126 for character in value):
        raise GmailConnectionError("oauth_exchange_failed")
    return value


def _parse_grant(payload: dict, *, previous_refresh: str = "") -> tuple[str, str, int]:
    scope = payload.get("scope", GMAIL_SCOPE if previous_refresh else "")
    # Google may omit unchanged scope on refresh. Do not adopt an explicitly broader grant.
    if not isinstance(scope, str) or scope.split() != [GMAIL_SCOPE]:
        raise GmailConnectionError("oauth_scope_mismatch")
    if str(payload.get("token_type", "")).lower() != "bearer":
        raise GmailConnectionError("oauth_exchange_failed")
    life = payload.get("expires_in")
    if type(life) is not int or not 1 <= life <= 86400:
        raise GmailConnectionError("oauth_exchange_failed")
    return _token(payload.get("access_token")), _token(payload.get("refresh_token", previous_refresh)), life


class GmailConnectionService:
    def __init__(self, state_store: OAuthStateStore | None = None):
        self._states = state_store or OAuthStateStore()

    async def start(self, *, tenant_id: int, actor_id: int, browser_session_id: str) -> str:
        client_id, _, redirect_uri = _client_config()
        if not browser_session_id:
            raise GmailConnectionError("connection_denied")
        async with async_session_maker() as session, session.begin():
            await _authorize_personal(session, tenant_id, actor_id)
            row = await _locked_slot(session, tenant_id, actor_id)
            pending = self._states.issue(
                tenant_id=tenant_id,
                actor_user_id=actor_id,
                provider_id=PROVIDER_ID,
                connection_id=row.id if row else None,
                redirect_uri=redirect_uri,
                browser_session_id=browser_session_id,
                setup=("gmail-link", _epoch(row)),
            )
        return (
            AUTHORIZE_URL
            + "?"
            + urlencode(
                {
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "state": pending.state_token,
                    "code_challenge": pending.code_challenge,
                    "code_challenge_method": "S256",
                    "scope": GMAIL_SCOPE,
                    "access_type": "offline",
                    "prompt": "consent select_account",
                    "include_granted_scopes": "false",
                }
            )
        )

    async def callback(
        self,
        *,
        tenant_id: int,
        actor_id: int,
        browser_session_id: str,
        state: str,
        code: str = "",
        cancelled: bool = False,
    ) -> str | None:
        client_id, client_secret, redirect_uri = _client_config()
        if not browser_session_id:
            raise GmailConnectionError("connection_denied")
        try:
            pending = self._states.consume(
                state,
                tenant_id=tenant_id,
                actor_user_id=actor_id,
                provider_id=PROVIDER_ID,
                browser_session_id=browser_session_id,
            )
        except OAuthStateError:
            raise GmailConnectionError("oauth_state_invalid") from None
        if pending.redirect_uri != redirect_uri:
            raise GmailConnectionError("oauth_state_invalid")
        if cancelled and code:
            raise GmailConnectionError("oauth_state_invalid")
        try:
            async with async_session_maker() as session, session.begin():
                await _authorize_personal(session, tenant_id, actor_id)
                row = await _locked_slot(session, tenant_id, actor_id)
                if (row.id if row else None) != pending.connection_id or pending.setup != ("gmail-link", _epoch(row)):
                    raise GmailConnectionError("oauth_state_invalid")
                if cancelled:
                    return None
                status, payload = await self._post(
                    TOKEN_URL,
                    {
                        "grant_type": "authorization_code",
                        "code": _token(code),
                        "redirect_uri": redirect_uri,
                        "code_verifier": pending.code_verifier,
                        "client_id": client_id,
                        "client_secret": client_secret,
                    },
                )
                if status != 200:
                    raise GmailConnectionError("oauth_exchange_failed")
                access, refresh, lifetime = _parse_grant(payload)
                email = await self._verify_profile(access)
                if row is not None and row.is_active and row.config.get("account_login") != email:
                    raise GmailConnectionError("oauth_account_mismatch")
                if row is None:
                    row = WorkspaceConnection(
                        tenant_id=tenant_id,
                        owner_user_id=actor_id,
                        platform=PROVIDER_ID,
                        provider_id=PROVIDER_ID,
                        auth_method=METHOD,
                        schema_version=CATALOG_VERSION,
                        label="Gmail API",
                        account_key=SLOT,
                    )
                    session.add(row)
                row.config = {"account_login": email, "grant_revision": secrets.token_hex(16)}
                row.is_active = True
                self._verified(row)
                await session.flush()
                secret_row = await session.get(WorkspaceConnectionSecret, row.id)
                if secret_row is None:
                    secret_row = WorkspaceConnectionSecret(connection_id=row.id)
                    session.add(secret_row)
                self._store(secret_row, access, refresh, lifetime)
                return email
        except IntegrityError:
            raise GmailConnectionError("oauth_state_invalid") from None

    async def preview(self, *, tenant_id: int, actor_id: int):
        client_id, secret, _ = _client_config()
        failure = ""
        result = ()
        async with async_session_maker() as session, session.begin():
            await _authorize_personal(session, tenant_id, actor_id)
            row = await _locked_slot(session, tenant_id, actor_id)
            if row is None or not row.is_active or row.state != "verified":
                raise GmailConnectionError("oauth_reauth_required")
            stored = await session.get(WorkspaceConnectionSecret, row.id)
            try:
                bundle = decode_secret_bundle(stored.secret_encrypted if stored else "")
                if bundle.get("scope") != GMAIL_SCOPE or bundle.get("token_type") != "Bearer":
                    raise GmailConnectionError("oauth_reauth_required")
                access = _token(bundle.get("access_token"))
                expiry = datetime.fromisoformat(bundle["expires_at"])
                if expiry <= datetime.now(timezone.utc) + timedelta(seconds=120):
                    access = await self._refresh(stored, bundle, client_id, secret, row.config["account_login"])
                result = await read_gmail_headers(access, expected_email=row.config["account_login"], limit=10)
                self._verified(row)
            except GmailAPIError as error:
                failure = error.code
            except (OAuthFlowError, KeyError, TypeError, ValueError):
                failure = "oauth_reauth_required"
            except GmailConnectionError as error:
                failure = error.code
            if failure in {
                "oauth_scope_mismatch",
                "oauth_account_mismatch",
                "oauth_reauth_required",
                "gmail_reauth_required",
                "gmail_account_mismatch",
            }:
                row.state = "reauth"
                row.check_code = "gmail_reauth_required"
                row.checked_at = datetime.now(timezone.utc)
        if failure:
            raise GmailConnectionError(failure)
        return result

    async def disconnect(self, *, tenant_id: int, actor_id: int) -> None:
        async with async_session_maker() as session, session.begin():
            await _authorize_personal(session, tenant_id, actor_id, removal=True)
            row = await _locked_slot(session, tenant_id, actor_id)
            if row is None or not row.is_active:
                raise GmailConnectionError("connection_denied")
            # Remote revocation can affect other workspace grants. Only clear the scoped vault row.
            grant = await session.get(WorkspaceConnectionSecret, row.id)
            if grant is not None:
                grant.secret_encrypted = ""
            row.config = {"grant_revision": secrets.token_hex(16)}
            row.is_active, row.state = False, "disabled"
            row.checked_at, row.check_code = None, None

    async def _refresh(self, stored, bundle, client_id, secret, expected_email) -> str:
        refresh = _token(bundle.get("refresh_token"))
        status, payload = await self._post(
            TOKEN_URL,
            {"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id, "client_secret": secret},
        )
        if status in (400, 401) and payload.get("error") in ("invalid_grant", "unauthorized_client", "invalid_client"):
            raise GmailConnectionError("oauth_reauth_required")
        if status != 200:
            raise GmailConnectionError("oauth_refresh_failed")
        access, refresh, lifetime = _parse_grant(payload, previous_refresh=refresh)
        if await self._verify_profile(access) != expected_email:
            raise GmailConnectionError("oauth_account_mismatch")
        self._store(stored, access, refresh, lifetime)
        return access

    @staticmethod
    async def _post(url: str, values: dict):
        try:
            async with asyncio.timeout(10), httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
                return await post_oauth_form(url, values, allowed_hosts=GOOGLE_HOSTS, http_client=client)
        except (OAuthNetworkError, httpx.HTTPError, TimeoutError):
            raise GmailConnectionError("google_unavailable") from None

    @staticmethod
    async def _verify_profile(access: str) -> str:
        try:
            return await verify_gmail_account(access)
        except GmailAPIError as error:
            raise GmailConnectionError(error.code) from None

    @staticmethod
    def _store(secret_row, access: str, refresh: str, lifetime: int):
        secret_row.secret_encrypted = encode_secret_bundle(
            access_token=access,
            refresh_token=refresh,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=lifetime),
            scope=GMAIL_SCOPE,
        )

    @staticmethod
    def _verified(row):
        row.state, row.check_code = "verified", "gmail_profile_verified"
        row.checked_at = datetime.now(timezone.utc)


gmail_connection = GmailConnectionService()
