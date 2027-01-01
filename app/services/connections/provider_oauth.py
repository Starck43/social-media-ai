"""1-click OAuth 2.0 connection flows for Yandex Mail, Mail.ru, Yandex Calendar, and Slack.

Security invariants:
- Single-use browser-session-bound `state` (+ PKCE S256 where supported) via `oauth_state_store`.
- Strict host allowlists, global DNS validation, and `follow_redirects=False` on all provider calls.
- Secrets encrypted at rest exclusively in `WorkspaceConnectionSecret.secret_encrypted` via `encode_secret_bundle`.
- Value-safe `ProviderOAuthError` codes only; tokens and secrets are never logged or returned in errors.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.integrations.calendar.transport import YANDEX_REST_ID
from app.integrations.calendar.yandex_api import CREATE_SCOPE
from app.integrations.calendar.yandex_rest import YandexRestCalendar
from app.integrations.catalog import CATALOG_VERSION, PROVIDERS, SLACK
from app.integrations.mail_check import check_mail
from app.integrations.oauth.network import (
    OAuthNetworkError,
    ResolverCallable,
    default_dns_resolver,
    post_oauth_form,
    validate_oauth_url,
)
from app.integrations.oauth.service import OAuthFlowError, decode_secret_bundle, encode_secret_bundle
from app.integrations.oauth.state import OAuthStateError, oauth_state_store
from app.models.calendar import CalendarChoice
from app.models.integrations.connection import WorkspaceConnection, WorkspaceConnectionSecret
from app.services.calendar import yandex_picker
from app.services.calendar.contracts import CalendarError
from app.services.connections.visibility import provider_allowed

REFRESH_SAFETY_WINDOW_SECONDS = 120
DEFAULT_NON_EXPIRING_DAYS = 365

YANDEX_MAIL_CALLBACK_PATH = "/web/settings/mail-connections/yandex_mail/oauth/callback"
MAILRU_MAIL_CALLBACK_PATH = "/web/settings/mail-connections/mailru_mail/oauth/callback"
YANDEX_CALENDAR_CALLBACK_PATH = "/web/settings/calendar-connections/yandex/oauth/callback"
SLACK_CALLBACK_PATH = "/web/settings/slack-connections/oauth/callback"

YANDEX_MAIL_SCOPE = "login:email mail:imap_ro"
MAILRU_MAIL_SCOPE = "userinfo mail.imap"
CALENDAR_CREATE_ONLY = "calendar:calendars.write"
YANDEX_CALENDAR_SCOPE = "calendar:calendars.read calendar:events.read"
YANDEX_CONNECTIONS = {"yandex_mail": "MAIL", "yandex_calendar": "CALENDAR"}
SLACK_USER_SCOPE = "channels:read,groups:read,channels:history,groups:history,users:read"

MAIL_OAUTH_PROVIDERS = frozenset({"yandex_mail", "mailru_mail"})


class ProviderOAuthError(RuntimeError):
    """Sanitized, value-safe error raised during 1-click provider OAuth."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ProviderOAuthSpec:
    provider_id: str
    authorize_url: str
    token_url: str
    userinfo_url: str | None
    callback_path: str
    scope: str
    allowed_hosts: tuple[str, ...]
    require_https_redirect: bool = False
    use_pkce: bool = True


SPECS: dict[str, ProviderOAuthSpec] = {
    "yandex_mail": ProviderOAuthSpec(
        provider_id="yandex_mail",
        authorize_url="https://oauth.yandex.ru/authorize",
        token_url="https://oauth.yandex.ru/token",
        userinfo_url="https://login.yandex.ru/info?format=json",
        callback_path=YANDEX_MAIL_CALLBACK_PATH,
        scope=YANDEX_MAIL_SCOPE,
        allowed_hosts=("oauth.yandex.ru", "login.yandex.ru"),
        require_https_redirect=False,
        use_pkce=True,
    ),
    "mailru_mail": ProviderOAuthSpec(
        provider_id="mailru_mail",
        authorize_url="https://oauth.mail.ru/login",
        token_url="https://oauth.mail.ru/token",
        userinfo_url="https://oauth.mail.ru/userinfo",
        callback_path=MAILRU_MAIL_CALLBACK_PATH,
        scope=MAILRU_MAIL_SCOPE,
        allowed_hosts=("oauth.mail.ru",),
        require_https_redirect=False,
        use_pkce=True,
    ),
    "yandex_calendar": ProviderOAuthSpec(
        provider_id="yandex_calendar",
        authorize_url="https://oauth.yandex.ru/authorize",
        token_url="https://oauth.yandex.ru/token",
        userinfo_url="https://login.yandex.ru/info?format=json",
        callback_path=YANDEX_CALENDAR_CALLBACK_PATH,
        scope=YANDEX_CALENDAR_SCOPE,
        allowed_hosts=("oauth.yandex.ru", "login.yandex.ru"),
        require_https_redirect=False,
        use_pkce=True,
    ),
    "slack": ProviderOAuthSpec(
        provider_id="slack",
        authorize_url="https://slack.com/oauth/v2/authorize",
        token_url="https://slack.com/api/oauth.v2.access",
        userinfo_url="https://slack.com/api/auth.test",
        callback_path=SLACK_CALLBACK_PATH,
        scope=SLACK_USER_SCOPE,
        allowed_hosts=("slack.com",),
        require_https_redirect=True,
        use_pkce=False,
    ),
}


def _secret_value(attr: str) -> str:
    raw = getattr(settings, attr, None)
    if raw is None:
        return ""
    if hasattr(raw, "get_secret_value"):
        return str(raw.get_secret_value() or "").strip()
    return str(raw).strip()


def _str_value(attr: str) -> str:
    return str(getattr(settings, attr, "") or "").strip()


def _redirect_uri(callback_path: str, *, require_https: bool) -> str | None:
    base = _str_value("PUBLIC_BASE_URL").rstrip("/")
    if not base:
        return None
    try:
        url = urlsplit(base)
        port = url.port
    except ValueError:
        return None
    if (
        not url.hostname
        or url.username is not None
        or url.password is not None
        or url.path
        or "?" in base
        or "#" in base
        or any(char.isspace() or ord(char) < 32 or char == "\\" for char in base)
        or port == 0
    ):
        return None
    if url.scheme != "https":
        if require_https or not (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}):
            return None
    return base + callback_path


def _client_credentials(provider_id: str) -> tuple[str, str]:
    if kind := YANDEX_CONNECTIONS.get(provider_id):
        cid = _str_value(f"YANDEX_{kind}_CLIENT_ID")
        secret = _secret_value(f"YANDEX_{kind}_CLIENT_SECRET")
        # An ID is reserved even when its secret is missing. Disk write uses the same comparison.
        reserved = {
            _str_value(f"YANDEX_{other}_CLIENT_ID").casefold()
            for other in ("AUTH", "DISK", "DISK_WRITE", "MAIL", "CALENDAR")
            if other != kind
        }
        return (cid, secret) if cid and secret and cid.casefold() not in reserved else ("", "")
    if provider_id == "mailru_mail":
        return _str_value("MAILRU_OAUTH_CLIENT_ID"), _secret_value("MAILRU_OAUTH_CLIENT_SECRET")
    if provider_id == "slack":
        return _str_value("SLACK_OAUTH_CLIENT_ID"), _secret_value("SLACK_OAUTH_CLIENT_SECRET")
    return "", ""


def _yandex_granted_scope(payload: dict, expected: str) -> str:
    # Yandex may omit scope when it is identical to the request. Never silently accept broader permissions.
    granted = payload.get("scope", expected)
    if (
        not isinstance(expected, str)
        or not expected
        or not isinstance(granted, str)
        or set(granted.split()) != set(expected.split())
    ):
        raise ProviderOAuthError("unexpected_scope")
    return expected


def provider_oauth_configured(provider_id: str) -> bool:
    spec = SPECS.get(provider_id)
    if spec is None:
        return False
    cid, csec = _client_credentials(provider_id)
    if not cid or not csec:
        return False
    return _redirect_uri(spec.callback_path, require_https=spec.require_https_redirect) is not None


def yandex_mail_oauth_configured() -> bool:
    return provider_oauth_configured("yandex_mail")


def mailru_mail_oauth_configured() -> bool:
    return provider_oauth_configured("mailru_mail")


def yandex_calendar_write_enabled() -> bool:
    from app.services.calendar.service import CAPABILITY
    from app.services.commands.ledger import _is_capability_enabled
    from app.services.commands.registry import get_capability

    return settings.CALENDAR_EVENT_WRITE_ENABLED and _is_capability_enabled(get_capability(CAPABILITY))


def _require_calendar_write() -> None:
    if not yandex_calendar_write_enabled():
        raise ProviderOAuthError("calendar_write_disabled")


def yandex_calendar_oauth_configured() -> bool:
    return provider_oauth_configured("yandex_calendar")


def slack_oauth_configured() -> bool:
    return provider_oauth_configured("slack")


def _validate_code(code: str) -> str:
    cleaned = (code or "").strip()
    if not 1 <= len(cleaned) <= 4096 or any(not 33 <= ord(char) <= 126 for char in cleaned):
        raise ProviderOAuthError("invalid_code")
    return cleaned


def _validate_token(token: Any) -> str:
    if not isinstance(token, str):
        raise ProviderOAuthError("invalid_token_response")
    cleaned = token.strip()
    if not 1 <= len(cleaned) <= 4096 or any(not 33 <= ord(char) <= 126 for char in cleaned):
        raise ProviderOAuthError("invalid_token_response")
    return cleaned


async def _get_oauth_json(
    url: str,
    *,
    allowed_hosts: tuple[str, ...],
    headers: dict[str, str],
    timeout: float = 15.0,
    http_client: httpx.AsyncClient | None = None,
    resolver: ResolverCallable = default_dns_resolver,
) -> dict[str, Any]:
    try:
        validate_oauth_url(url, allowed_hosts=allowed_hosts, resolver=resolver)
        if http_client is not None:
            resp = await http_client.get(url, headers=headers, follow_redirects=False, timeout=timeout)
        else:
            async with httpx.AsyncClient(follow_redirects=False, timeout=timeout, verify=True) as client:
                resp = await client.get(url, headers=headers)
    except (OAuthNetworkError, httpx.HTTPError, OSError, TimeoutError) as exc:
        raise ProviderOAuthError("provider_unavailable") from exc
    if resp.status_code != 200:
        raise ProviderOAuthError("profile_lookup_failed")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise ProviderOAuthError("profile_lookup_failed") from exc
    if not isinstance(payload, dict):
        raise ProviderOAuthError("profile_lookup_failed")
    return payload


async def _authorize_workspace_write(tenant_id: int, actor_id: int, provider_id: str) -> None:
    from app.models.managers.workspace_connection_manager import _authorize

    async with async_session_maker() as session, session.begin():
        await _authorize(session, tenant_id, actor_id, write=True, require_source_view=True)
        if not await provider_allowed(session, actor_id, provider_id):
            raise ProviderOAuthError("connection_denied")


async def _authorize_calendar_create() -> tuple[int, int]:
    from app.services.planner.tasks import planner_service
    from app.types import ActionType

    async with async_session_maker() as session, session.begin():
        tenant_id, actor_id, _role = await planner_service._actor(session, ActionType.CREATE, member_channel="web")
        if not await provider_allowed(session, actor_id, "yandex_calendar"):
            raise ProviderOAuthError("connection_denied")
        return tenant_id, actor_id


async def _yandex_oauth_target(
    session, tenant_id: int, actor_id: int, provider_id: str, connection_id: int, *, lock: bool = False
) -> WorkspaceConnection:
    stmt = select(WorkspaceConnection).where(
        WorkspaceConnection.tenant_id == tenant_id,
        WorkspaceConnection.owner_user_id == actor_id,
        WorkspaceConnection.provider_id == provider_id,
        WorkspaceConnection.id == connection_id,
        WorkspaceConnection.auth_method == "oauth2",
        WorkspaceConnection.is_active.is_(True),
    )
    row = await session.scalar(stmt.with_for_update() if lock else stmt)
    if row is None:
        raise ProviderOAuthError("connection_denied")
    if provider_id == "yandex_calendar" and str((row.config or {}).get("calendar_id", "")).startswith("/"):
        raise ProviderOAuthError("calendar_reselect")
    return row


async def _check_yandex_oauth_target(tenant_id, actor_id, provider_id, connection_id):
    if provider_id in YANDEX_CONNECTIONS and connection_id is not None:
        if type(connection_id) is not int or not 1 <= connection_id <= 2_147_483_647:
            raise ProviderOAuthError("connection_denied")
        async with async_session_maker() as session, session.begin():
            row = await _yandex_oauth_target(session, tenant_id, actor_id, provider_id, connection_id)
            if provider_id == "yandex_calendar":
                return (row.config or {}).get("calendar_id")
            return row.account_key


async def start_provider_oauth(
    *,
    provider_id: str,
    tenant_id: int,
    actor_id: int,
    session_id: str,
    connection_id: int | None = None,
    setup: tuple[str, str] = ("oauth2", ""),
) -> str:
    spec = SPECS.get(provider_id)
    if spec is None:
        raise ProviderOAuthError("unsupported_provider")
    redirect_uri = _redirect_uri(spec.callback_path, require_https=spec.require_https_redirect)
    cid, csec = _client_credentials(provider_id)
    if not cid or not csec or redirect_uri is None:
        raise ProviderOAuthError("not_configured")
    if not isinstance(session_id, str) or not session_id:
        raise ProviderOAuthError("invalid_session")

    creating = provider_id == "yandex_calendar" and setup and len(setup) == 2 and setup[0] == "new_calendar"
    if provider_id == "yandex_calendar":
        if creating:
            active = yandex_picker.current(tenant_id=tenant_id, actor_id=actor_id, session_id=session_id)
            if connection_id is not None or not active or active[0] != setup[1] or active[1].create_bundle:
                raise ProviderOAuthError("invalid_state")
            if active[1].client_id != cid:
                raise ProviderOAuthError("client_changed")
        elif setup not in {("read_only", ""), ("oauth2", ""), ("read_write", "")} and not (
            setup == ("choose_calendar", "") and connection_id is None
        ):
            raise ProviderOAuthError("read_only_required")
        if await _authorize_calendar_create() != (tenant_id, actor_id):
            raise ProviderOAuthError("connection_denied")
    else:
        await _authorize_workspace_write(tenant_id, actor_id, provider_id)
    target = await _check_yandex_oauth_target(tenant_id, actor_id, provider_id, connection_id)
    write = provider_id == "yandex_calendar" and setup == ("read_write", "")
    if write:
        _require_calendar_write()
    if write and connection_id is not None:
        if not isinstance(target, str) or not YANDEX_REST_ID.fullmatch(target):
            raise ProviderOAuthError("connection_denied")
        # The second setup field is server-owned. Bind consent to this exact destination.
        setup = ("read_write", target)

    try:
        pending = oauth_state_store.issue(
            tenant_id=tenant_id,
            actor_user_id=actor_id,
            provider_id=provider_id,
            connection_id=connection_id,
            redirect_uri=redirect_uri,
            use_pkce=spec.use_pkce,
            browser_session_id=session_id,
            setup=setup,
            client_id=cid if provider_id in YANDEX_CONNECTIONS else None,
        )
    except OAuthStateError as exc:
        raise ProviderOAuthError(exc.code) from exc

    params: dict[str, str] = {
        "response_type": "code",
        "client_id": cid,
        "redirect_uri": redirect_uri,
        "state": pending.state_token,
    }
    if creating:
        params["scope"] = CALENDAR_CREATE_ONLY
    elif provider_id == "slack":
        params["user_scope"] = spec.scope
    else:
        params["scope"] = CREATE_SCOPE if write else spec.scope
    if provider_id in {"yandex_mail", "yandex_calendar"}:
        params["force_confirm"] = "yes"
    elif provider_id == "mailru_mail":
        params["prompt_force"] = "1"
    if spec.use_pkce and pending.code_challenge:
        params["code_challenge"] = pending.code_challenge
        params["code_challenge_method"] = "S256"

    return f"{spec.authorize_url}?{urlencode(params)}"


def _compute_expires_at(token_payload: dict[str, Any], *, now: datetime | None = None) -> datetime:
    current = now or datetime.now(timezone.utc)
    raw_exp = token_payload.get("expires_in")
    if isinstance(raw_exp, (int, float)) and raw_exp > 0:
        return current + timedelta(seconds=int(raw_exp))
    if isinstance(raw_exp, str) and raw_exp.isdigit() and int(raw_exp) > 0:
        return current + timedelta(seconds=int(raw_exp))
    return current + timedelta(days=DEFAULT_NON_EXPIRING_DAYS)


async def _exchange_code(
    spec: ProviderOAuthSpec,
    *,
    code: str,
    redirect_uri: str,
    code_verifier: str | None,
    expected_client_id: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    resolver: ResolverCallable = default_dns_resolver,
) -> dict[str, Any]:
    cid, csec = _client_credentials(spec.provider_id)
    if not cid or not csec:
        raise ProviderOAuthError("not_configured")
    if spec.provider_id in YANDEX_CONNECTIONS and cid != expected_client_id:
        raise ProviderOAuthError("invalid_state")
    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": cid,
        "client_secret": csec,
        "redirect_uri": redirect_uri,
    }
    if spec.use_pkce and code_verifier:
        form["code_verifier"] = code_verifier
    try:
        status_code, payload = await post_oauth_form(
            spec.token_url,
            data=form,
            allowed_hosts=spec.allowed_hosts,
            http_client=http_client,
            resolver=resolver,
        )
    except (OAuthNetworkError, httpx.HTTPError, OSError, TimeoutError) as exc:
        raise ProviderOAuthError("token_exchange_failed") from exc
    if status_code != 200:
        raise ProviderOAuthError("token_exchange_failed")
    return payload


async def _resolve_mail_identity(
    spec: ProviderOAuthSpec,
    access_token: str,
    *,
    http_client: httpx.AsyncClient | None = None,
    resolver: ResolverCallable = default_dns_resolver,
) -> tuple[str, str]:
    assert spec.userinfo_url is not None
    if spec.provider_id == "yandex_mail":
        info = await _get_oauth_json(
            spec.userinfo_url,
            allowed_hosts=spec.allowed_hosts,
            headers={"Authorization": f"OAuth {access_token}", "Accept": "application/json"},
            http_client=http_client,
            resolver=resolver,
        )
        # A login is not proof of a mailbox address (especially for a custom domain).
        raw_email = str(info.get("default_email") or "").strip().lower()
        label = str(info.get("real_name") or info.get("display_name") or raw_email).strip()[:100]
    else:
        info = await _get_oauth_json(
            spec.userinfo_url,
            allowed_hosts=spec.allowed_hosts,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            http_client=http_client,
            resolver=resolver,
        )
        raw_email = str(info.get("email") or "").strip().lower()
        label = str(info.get("name") or raw_email).strip()[:100]
    if not raw_email or "@" not in raw_email or any(ord(c) < 32 for c in raw_email):
        raise ProviderOAuthError("email_unavailable")
    return raw_email, label or raw_email


async def complete_mail_oauth(
    *,
    provider_id: str,
    tenant_id: int,
    actor_id: int,
    session_id: str,
    state: str,
    code: str,
    cancelled: bool,
    http_client: httpx.AsyncClient | None = None,
    resolver: ResolverCallable = default_dns_resolver,
    mail_checker=None,
) -> dict[str, Any]:
    if provider_id not in MAIL_OAUTH_PROVIDERS:
        raise ProviderOAuthError("unsupported_provider")
    spec = SPECS[provider_id]
    try:
        pending = oauth_state_store.consume(
            state,
            tenant_id=tenant_id,
            actor_user_id=actor_id,
            provider_id=provider_id,
            browser_session_id=session_id,
        )
    except OAuthStateError:
        raise ProviderOAuthError("invalid_state") from None
    if cancelled:
        raise ProviderOAuthError("cancelled")
    redirect_uri = _redirect_uri(spec.callback_path, require_https=spec.require_https_redirect)
    if redirect_uri is None or pending.redirect_uri != redirect_uri:
        raise ProviderOAuthError("invalid_state")
    clean_code = _validate_code(code)

    await _authorize_workspace_write(tenant_id, actor_id, provider_id)
    await _check_yandex_oauth_target(tenant_id, actor_id, provider_id, pending.connection_id)
    token_payload = await _exchange_code(
        spec,
        code=clean_code,
        redirect_uri=redirect_uri,
        code_verifier=pending.code_verifier,
        expected_client_id=pending.client_id,
        http_client=http_client,
        resolver=resolver,
    )
    access_token = _validate_token(token_payload.get("access_token"))
    refresh_token = str(token_payload.get("refresh_token") or "").strip() or None
    scope = (
        _yandex_granted_scope(token_payload, spec.scope)
        if provider_id == "yandex_mail"
        else str(token_payload.get("scope") or spec.scope).strip()
    )
    expires_at = _compute_expires_at(token_payload)

    email, display_name = await _resolve_mail_identity(spec, access_token, http_client=http_client, resolver=resolver)
    if provider_id == "yandex_mail" and pending.connection_id is not None:
        expected_email = await _check_yandex_oauth_target(tenant_id, actor_id, provider_id, pending.connection_id)
        if expected_email != email:
            raise ProviderOAuthError("account_mismatch")
    checker = mail_checker or check_mail
    check_res = await asyncio.to_thread(checker, provider_id, email, access_token, None, "oauth2")

    provider_meta = PROVIDERS[provider_id]
    config = {**dict(provider_meta.defaults), "account_login": email}
    encrypted_bundle = encode_secret_bundle(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        scope=scope,
        token_type="Bearer",
        client_id=pending.client_id if provider_id == "yandex_mail" else None,
    )
    now = datetime.now(timezone.utc)

    from app.models.managers.workspace_connection_manager import _authorize

    async with async_session_maker() as session, session.begin():
        await _authorize(session, tenant_id, actor_id, write=True, require_source_view=True)
        if not await provider_allowed(session, actor_id, provider_id):
            raise ProviderOAuthError("connection_denied")
        if provider_id == "yandex_mail" and pending.connection_id is not None:
            existing = await _yandex_oauth_target(
                session, tenant_id, actor_id, provider_id, pending.connection_id, lock=True
            )
            if existing.account_key != email:
                raise ProviderOAuthError("account_mismatch")
        else:
            existing = (
                await session.execute(
                    select(WorkspaceConnection)
                    .where(
                        WorkspaceConnection.tenant_id == tenant_id,
                        WorkspaceConnection.owner_user_id == actor_id,
                        WorkspaceConnection.provider_id == provider_id,
                        WorkspaceConnection.account_key == email,
                        # Manual app-password and OAuth rows share mailboxes but not their identity.
                        WorkspaceConnection.auth_method == "oauth2" if provider_id == "yandex_mail" else True,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
        if existing is None:
            conn = WorkspaceConnection(
                tenant_id=tenant_id,
                owner_user_id=actor_id,
                platform=provider_meta.platform,
                provider_id=provider_id,
                auth_method="oauth2",
                schema_version=CATALOG_VERSION,
                label=display_name or provider_meta.label,
                account_key=email,
                is_active=True,
                state=check_res.state,
                check_code=check_res.code,
                checked_at=now,
                config=config,
            )
            session.add(conn)
            await session.flush()
        else:
            conn = existing
            if provider_id == "yandex_mail" and check_res.state != "verified":
                # Keep the previous binding and secret on a failed reconnect.
                raise ProviderOAuthError("mail_check_failed")
            conn.auth_method = "oauth2"
            conn.schema_version = CATALOG_VERSION
            if provider_id != "yandex_mail":
                conn.label = display_name or conn.label or provider_meta.label
            conn.is_active = True
            conn.state = check_res.state
            conn.check_code = check_res.code
            conn.checked_at = now
            conn.config = {**(conn.config or {}), **config}

        secret_row = await session.get(WorkspaceConnectionSecret, conn.id)
        if secret_row is None:
            session.add(WorkspaceConnectionSecret(connection_id=conn.id, secret_encrypted=encrypted_bundle))
        else:
            secret_row.secret_encrypted = encrypted_bundle

        return {"connection_id": conn.id, "email": email, "state": conn.state, "check_code": conn.check_code}


async def complete_yandex_calendar_oauth(
    *,
    tenant_id: int,
    actor_id: int,
    session_id: str,
    state: str,
    code: str,
    cancelled: bool,
    http_client: httpx.AsyncClient | None = None,
    resolver: ResolverCallable = default_dns_resolver,
    calendar_factory=None,
    from_sources: bool = False,
) -> dict[str, Any]:
    spec = SPECS["yandex_calendar"]
    try:
        pending = oauth_state_store.consume(
            state,
            tenant_id=tenant_id,
            actor_user_id=actor_id,
            provider_id="yandex_calendar",
            browser_session_id=session_id,
        )
    except OAuthStateError:
        raise ProviderOAuthError("invalid_state") from None
    if cancelled:
        raise ProviderOAuthError("cancelled")
    redirect_uri = _redirect_uri(spec.callback_path, require_https=spec.require_https_redirect)
    if redirect_uri is None or pending.redirect_uri != redirect_uri:
        raise ProviderOAuthError("invalid_state")
    clean_code = _validate_code(code)

    identity = await _authorize_calendar_create()
    if identity != (tenant_id, actor_id):
        raise ProviderOAuthError("connection_denied")
    target = await _check_yandex_oauth_target(tenant_id, actor_id, "yandex_calendar", pending.connection_id)
    write = pending.setup == ("read_write", target or "")
    if write:
        _require_calendar_write()
    creating = pending.connection_id is None and pending.setup and pending.setup[0] == "new_calendar"
    choose = pending.connection_id is None and pending.setup == ("choose_calendar", "")
    if not creating and not choose and not write and pending.setup not in {("read_only", ""), ("oauth2", "")}:
        raise ProviderOAuthError("connection_denied")

    token_payload = await _exchange_code(
        spec,
        code=clean_code,
        redirect_uri=redirect_uri,
        code_verifier=pending.code_verifier,
        expected_client_id=pending.client_id,
        http_client=http_client,
        resolver=resolver,
    )
    access_token = _validate_token(token_payload.get("access_token"))
    refresh_token = str(token_payload.get("refresh_token") or "").strip() or None
    if creating:
        _yandex_granted_scope(token_payload, CALENDAR_CREATE_ONLY)
        try:
            grant = yandex_picker.consume(
                pending.setup[1], tenant_id=tenant_id, actor_id=actor_id, session_id=session_id
            )
        except OAuthStateError:
            raise ProviderOAuthError("invalid_state") from None
        if grant.client_id != pending.client_id or grant.create_bundle:
            raise ProviderOAuthError("client_changed")
        # This extra credential lives only until the next picker POST. Never persist its refresh token.
        create_bundle = encode_secret_bundle(
            access_token=access_token,
            refresh_token=None,
            expires_at=_compute_expires_at(token_payload),
            scope=CALENDAR_CREATE_ONLY,
            token_type="OAuth",
            client_id=pending.client_id,
        )
        return _calendar_picker_result(replace(grant, create_bundle=create_bundle))
    scope = _yandex_granted_scope(token_payload, CREATE_SCOPE if write else spec.scope)
    expires_at = _compute_expires_at(token_payload)

    calendars = await _discover_yandex_calendars(
        access_token,
        write=write,
        renewing=pending.connection_id is not None,
        target=target,
        calendar_factory=calendar_factory,
    )
    encrypted_bundle = encode_secret_bundle(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        scope=scope,
        token_type="OAuth",
        client_id=pending.client_id,
    )

    grant = yandex_picker.CalendarGrant(
        tenant_id,
        actor_id,
        session_id,
        pending.client_id,
        encrypted_bundle,
        calendars,
        from_sources=from_sources,
        write_consent=write,
    )
    if pending.connection_id is None and (choose or write or len(calendars) != 1):
        return _calendar_picker_result(grant)
    return await save_yandex_calendar(grant, 0, connection_id=pending.connection_id)


async def _discover_yandex_calendars(access_token, *, write, renewing=False, target=None, calendar_factory=None):
    try:
        adapter = (calendar_factory or YandexRestCalendar)(access_token)
        calendars = await adapter.discover()
    except CalendarError as exc:
        if exc.code in {"reauth", "calendar_rate_limited"}:
            raise ProviderOAuthError(exc.code) from exc
        raise ProviderOAuthError("calendar_discovery_failed") from exc
    if renewing:
        calendars = [item for item in calendars if item["id"] == target]
        if not calendars:
            raise ProviderOAuthError("calendar_not_found")
    if write and calendars:
        _require_calendar_write()
        calendars = [item for item in calendars if item.get("can_create_events") is True]
        if not calendars:
            raise ProviderOAuthError("calendar_not_writable")

    return tuple((item["id"], str(item.get("label") or "Календарь")[:100]) for item in calendars)


def _calendar_picker_result(grant):
    return {
        "picker": yandex_picker.offer(grant),
        "labels": [label for _, label in grant.calendars],
        "write_consent": grant.write_consent,
    }


async def retry_yandex_calendar_discovery(grant: yandex_picker.CalendarGrant) -> dict[str, Any]:
    """Only an empty first connection may retry. Replacing the handle preserves the original deadline."""
    if (
        grant.create_bundle
        or grant.calendars
        or await _authorize_calendar_create() != (grant.tenant_id, grant.actor_id)
    ):
        raise ProviderOAuthError("connection_denied")
    if _client_credentials("yandex_calendar")[0] != grant.client_id:
        raise ProviderOAuthError("client_changed")
    if grant.write_consent:
        _require_calendar_write()
    try:
        token = decode_secret_bundle(grant.encrypted_bundle)["access_token"]
    except OAuthFlowError:
        raise ProviderOAuthError("invalid_state") from None
    calendars = await _discover_yandex_calendars(_validate_token(token), write=grant.write_consent)
    return _calendar_picker_result(replace(grant, calendars=calendars))


async def create_and_connect_yandex_calendar(grant: yandex_picker.CalendarGrant, name: str):
    """Consume a one-off creation grant, then bind only an ID visible through the original grant."""
    from time import monotonic

    from app.integrations.calendar.yandex_create_calendar import create_calendar
    from app.services.planner.tasks import PlannerUnavailable

    if not grant.create_bundle or await _authorize_calendar_create() != (grant.tenant_id, grant.actor_id):
        raise ProviderOAuthError("connection_denied")
    if _client_credentials("yandex_calendar")[0] != grant.client_id:
        raise ProviderOAuthError("client_changed")
    if grant.write_consent:
        _require_calendar_write()
    try:
        extra = decode_secret_bundle(grant.create_bundle)
        original = decode_secret_bundle(grant.encrypted_bundle)
    except OAuthFlowError:
        raise ProviderOAuthError("invalid_state") from None
    if extra.get("client_id") != grant.client_id or extra.get("scope") != CALENDAR_CREATE_ONLY:
        raise ProviderOAuthError("invalid_state")
    if monotonic() >= grant.deadline:
        raise ProviderOAuthError("invalid_state")
    try:
        created_id = await create_calendar(extra["access_token"], name)
    except CalendarError as exc:
        raise ProviderOAuthError(exc.code) from None
    try:
        calendars = await _discover_yandex_calendars(
            original["access_token"], write=grant.write_consent, renewing=True, target=created_id
        )
        if monotonic() >= grant.deadline:
            raise ProviderOAuthError("invalid_state")
        return await save_yandex_calendar(replace(grant, calendars=calendars, create_bundle=None), 0)
    except (ProviderOAuthError, PermissionError, PlannerUnavailable):
        raise ProviderOAuthError("calendar_created_unlinked") from None


async def save_yandex_calendar(
    grant: yandex_picker.CalendarGrant, index: int, *, connection_id: int | None = None
) -> dict[str, Any]:
    """Persist one discovered calendar. A renewal never changes the bound calendar."""
    if grant.create_bundle:
        raise ProviderOAuthError("invalid_state")
    tenant_id, actor_id = grant.tenant_id, grant.actor_id
    if grant.write_consent:
        _require_calendar_write()
    if _client_credentials("yandex_calendar")[0] != grant.client_id:
        raise ProviderOAuthError("client_changed")
    if not 0 <= index < len(grant.calendars):
        raise ProviderOAuthError("calendar_not_found")
    chosen_path, chosen_label = grant.calendars[index]
    encrypted_bundle = grant.encrypted_bundle
    access = {
        "calendar_api": "rest",
        "read_only": not grant.write_consent,
        "write_consent": grant.write_consent,
        "consented_by": actor_id,
    }

    from app.services.planner.tasks import planner_service
    from app.types import ActionType

    async with async_session_maker() as session, session.begin():
        current = await planner_service._actor(session, ActionType.CREATE, member_channel="web")
        if current[:2] != (tenant_id, actor_id):
            raise ProviderOAuthError("connection_denied")
        if not await provider_allowed(session, actor_id, "yandex_calendar"):
            raise ProviderOAuthError("connection_denied")
        if connection_id is not None:
            conn = await _yandex_oauth_target(session, tenant_id, actor_id, "yandex_calendar", connection_id, lock=True)
            existing_cal = (conn.config or {}).get("calendar_id")
            if existing_cal != chosen_path or (grant.write_consent and conn.config.get("calendar_api") != "rest"):
                raise ProviderOAuthError("calendar_not_found")
            conn.label = chosen_label
            conn.auth_method = "oauth2"
            conn.is_active = True
            conn.state = "verified"
            conn.config = {**(conn.config or {}), **access}
        else:
            duplicate = await session.scalar(
                select(WorkspaceConnection.id)
                .where(
                    WorkspaceConnection.tenant_id == tenant_id,
                    WorkspaceConnection.owner_user_id == actor_id,
                    WorkspaceConnection.provider_id == "yandex_calendar",
                    WorkspaceConnection.is_active.is_(True),
                    WorkspaceConnection.config["calendar_id"].as_string() == chosen_path,
                )
                .limit(1)
            )
            if duplicate is not None:
                raise ProviderOAuthError("calendar_already_connected")
            conn = WorkspaceConnection(
                tenant_id=tenant_id,
                owner_user_id=actor_id,
                platform="calendar",
                provider_id="yandex_calendar",
                auth_method="oauth2",
                schema_version=1,
                label=chosen_label,
                account_key="calendar:" + uuid.uuid4().hex,
                is_active=True,
                state="verified",
                config={"calendar_id": chosen_path, **access},
            )
            session.add(conn)
            await session.flush()

        secret_row = await session.get(WorkspaceConnectionSecret, conn.id)
        if grant.write_consent:
            _require_calendar_write()
        if secret_row is None:
            session.add(WorkspaceConnectionSecret(connection_id=conn.id, secret_encrypted=encrypted_bundle))
        else:
            secret_row.secret_encrypted = encrypted_bundle

        choice = await session.scalar(
            select(CalendarChoice)
            .where(CalendarChoice.tenant_id == tenant_id, CalendarChoice.owner_user_id == actor_id)
            .with_for_update()
        )
        if choice is None:
            session.add(CalendarChoice(tenant_id=tenant_id, owner_user_id=actor_id))

        return {"connection_id": conn.id, "calendar_id": conn.config["calendar_id"], "state": conn.state}


async def complete_slack_oauth(
    *,
    tenant_id: int,
    actor_id: int,
    session_id: str,
    state: str,
    code: str,
    cancelled: bool,
    http_client: httpx.AsyncClient | None = None,
    resolver: ResolverCallable = default_dns_resolver,
) -> dict[str, Any]:
    spec = SPECS["slack"]
    try:
        pending = oauth_state_store.consume(
            state,
            tenant_id=tenant_id,
            actor_user_id=actor_id,
            provider_id="slack",
            browser_session_id=session_id,
        )
    except OAuthStateError:
        raise ProviderOAuthError("invalid_state") from None
    if cancelled:
        raise ProviderOAuthError("cancelled")
    redirect_uri = _redirect_uri(spec.callback_path, require_https=spec.require_https_redirect)
    if redirect_uri is None or pending.redirect_uri != redirect_uri:
        raise ProviderOAuthError("invalid_state")
    clean_code = _validate_code(code)

    await _authorize_workspace_write(tenant_id, actor_id, "slack")
    token_payload = await _exchange_code(
        spec,
        code=clean_code,
        redirect_uri=redirect_uri,
        code_verifier=None,
        http_client=http_client,
        resolver=resolver,
    )
    if token_payload.get("ok") is not True:
        raise ProviderOAuthError("token_exchange_failed")

    authed_user = token_payload.get("authed_user")
    team = token_payload.get("team")
    if not isinstance(authed_user, dict) or not isinstance(team, dict):
        raise ProviderOAuthError("invalid_token_response")

    access_token = _validate_token(authed_user.get("access_token"))
    user_id = str(authed_user.get("id") or "").strip()
    team_id = str(team.get("id") or "").strip()
    team_name = str(team.get("name") or "Slack").strip()[:80]
    scope = str(authed_user.get("scope") or spec.scope).strip()
    refresh_token = str(authed_user.get("refresh_token") or "").strip() or None
    if not user_id or not team_id or not scope:
        raise ProviderOAuthError("invalid_token_response")

    expires_at = _compute_expires_at(authed_user)

    # Resolve canonical workspace hostname via Slack auth.test (fall back safely to workspace slug/id)
    hostname = f"{team_id.lower()}.slack.com"
    try:
        auth_info = await _get_oauth_json(
            spec.userinfo_url or "https://slack.com/api/auth.test",
            allowed_hosts=spec.allowed_hosts,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            http_client=http_client,
            resolver=resolver,
        )
        raw_url = str(auth_info.get("url") or "").strip()
        parsed_host = urlsplit(raw_url).hostname if raw_url else None
        if parsed_host and parsed_host.endswith(".slack.com"):
            hostname = parsed_host.lower()
    except ProviderOAuthError:
        pass

    account_key = f"{team_id}:{user_id}"
    encrypted_bundle = encode_secret_bundle(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        scope=scope,
        token_type="Bearer",
    )

    from app.models.managers.workspace_connection_manager import _authorize

    async with async_session_maker() as session, session.begin():
        await _authorize(session, tenant_id, actor_id, write=True, require_source_view=True)
        if not await provider_allowed(session, actor_id, "slack"):
            raise ProviderOAuthError("connection_denied")
        existing = (
            await session.execute(
                select(WorkspaceConnection)
                .where(
                    WorkspaceConnection.tenant_id == tenant_id,
                    WorkspaceConnection.owner_user_id == actor_id,
                    WorkspaceConnection.provider_id == SLACK.id,
                    WorkspaceConnection.account_key == account_key,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        existing_resources = (
            list(existing.config.get("resources") or [])
            if existing is not None and isinstance(existing.config, dict)
            else []
        )
        cfg = {
            "namespace": team_id,
            "subject": user_id,
            "hostname": hostname,
            "resources": [r for r in existing_resources if isinstance(r, str) and r],
        }
        if existing is None:
            conn = WorkspaceConnection(
                tenant_id=tenant_id,
                owner_user_id=actor_id,
                platform=SLACK.platform,
                provider_id=SLACK.id,
                auth_method=SLACK.auth_type,
                schema_version=CATALOG_VERSION,
                label=f"Slack · {team_name}"[:100],
                account_key=account_key,
                is_active=True,
                state="verified",
                config=cfg,
            )
            session.add(conn)
            await session.flush()
        else:
            conn = existing
            conn.platform = SLACK.platform
            conn.auth_method = SLACK.auth_type
            conn.schema_version = CATALOG_VERSION
            conn.label = f"Slack · {team_name}"[:100]
            conn.is_active = True
            conn.state = "verified"
            conn.config = cfg

        secret_row = await session.get(WorkspaceConnectionSecret, conn.id)
        if secret_row is None:
            session.add(WorkspaceConnectionSecret(connection_id=conn.id, secret_encrypted=encrypted_bundle))
        else:
            secret_row.secret_encrypted = encrypted_bundle

        return {"connection_id": conn.id, "hostname": hostname, "state": conn.state}


def validate_yandex_calendar_grant(conn: WorkspaceConnection, bundle: dict) -> None:
    """Check the grant against its connection. A valid read grant never authorizes a write."""
    config = conn.config or {}
    if conn.provider_id != "yandex_calendar" or config.get("calendar_api") != "rest":
        raise ProviderOAuthError("reauth_required")
    write = config.get("write_consent") is True
    expected = CREATE_SCOPE if write else YANDEX_CALENDAR_SCOPE
    try:
        _yandex_granted_scope({"scope": bundle.get("scope")}, expected)
    except ProviderOAuthError:
        raise ProviderOAuthError("reauth_required") from None
    if write and (
        conn.auth_method != "oauth2"
        or config.get("read_only") is not False
        or type(config.get("consented_by")) is not int
        or config["consented_by"] != conn.owner_user_id
        or not isinstance(config.get("calendar_id"), str)
        or not YANDEX_REST_ID.fullmatch(config["calendar_id"])
        or not bundle.get("client_id")
        or bundle["client_id"] != _client_credentials(conn.provider_id)[0]
    ):
        raise ProviderOAuthError("reauth_required")


async def resolve_oauth_access_token(
    session,
    conn: WorkspaceConnection,
    *,
    http_client: httpx.AsyncClient | None = None,
    resolver: ResolverCallable = default_dns_resolver,
    now: datetime | None = None,
) -> str:
    """Return a valid access token for an OAuth-backed workspace connection, refreshing if near expiry."""
    if conn.provider_id == "google_drive" or not await provider_allowed(
        session, conn.owner_user_id, conn.provider_id, config=conn.config
    ):
        raise ProviderOAuthError("connection_denied")
    secret_row = await session.get(WorkspaceConnectionSecret, conn.id)
    if secret_row is None or not secret_row.secret_encrypted:
        conn.state = "reauth"
        raise ProviderOAuthError("secret_unavailable")
    try:
        bundle = decode_secret_bundle(secret_row.secret_encrypted)
    except OAuthFlowError as exc:
        conn.state = "reauth"
        raise ProviderOAuthError("secret_unavailable") from exc

    access_token = str(bundle.get("access_token") or "").strip()
    if not access_token:
        conn.state = "reauth"
        raise ProviderOAuthError("secret_unavailable")

    # Existing CalDAV grants have different scopes and never enter the REST creator.
    if conn.provider_id == "yandex_calendar" and (conn.config or {}).get("calendar_api") == "rest":
        try:
            validate_yandex_calendar_grant(conn, bundle)
        except ProviderOAuthError:
            conn.state = "reauth"
            raise

    current = now or datetime.now(timezone.utc)
    exp_raw = bundle.get("expires_at")
    needs_refresh = False
    if isinstance(exp_raw, str) and exp_raw:
        try:
            exp_dt = datetime.fromisoformat(exp_raw)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            needs_refresh = exp_dt <= current + timedelta(seconds=REFRESH_SAFETY_WINDOW_SECONDS)
        except ValueError:
            needs_refresh = False

    if not needs_refresh:
        return access_token

    refresh_token = str(bundle.get("refresh_token") or "").strip()
    spec = SPECS.get(conn.provider_id)
    cid, csec = _client_credentials(conn.provider_id)
    yandex = conn.provider_id in YANDEX_CONNECTIONS
    if not refresh_token or spec is None or not cid or not csec or (yandex and bundle.get("client_id") != cid):
        conn.state = "reauth"
        raise ProviderOAuthError("reauth_required")

    try:
        status_code, payload = await post_oauth_form(
            spec.token_url,
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": cid,
                "client_secret": csec,
            },
            allowed_hosts=spec.allowed_hosts,
            http_client=http_client,
            resolver=resolver,
        )
    except (OAuthNetworkError, httpx.HTTPError, OSError, TimeoutError) as exc:
        conn.state = "reauth"
        raise ProviderOAuthError("reauth_required") from exc

    if status_code != 200 or not isinstance(payload.get("access_token"), str) or not payload["access_token"].strip():
        conn.state = "reauth"
        raise ProviderOAuthError("reauth_required")

    new_access = _validate_token(payload["access_token"])
    new_refresh = str(payload.get("refresh_token") or refresh_token).strip()
    new_scope = str(payload.get("scope") or bundle.get("scope") or spec.scope).strip()
    if yandex:
        try:
            new_scope = _yandex_granted_scope(payload, bundle.get("scope") or "")
        except ProviderOAuthError:
            conn.state = "reauth"
            raise ProviderOAuthError("reauth_required") from None
    new_expires = _compute_expires_at(payload, now=current)
    secret_row.secret_encrypted = encode_secret_bundle(
        access_token=new_access,
        refresh_token=new_refresh,
        expires_at=new_expires,
        scope=new_scope,
        token_type=str(bundle.get("token_type") or "Bearer"),
        client_id=cid if yandex else None,
    )
    return new_access
