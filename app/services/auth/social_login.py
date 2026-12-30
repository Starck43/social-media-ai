"""1-click OAuth 2.0 sign-in and registration via Google and Yandex ID (P23-T18).

Security invariants:
- Single-use browser-session-bound `state` + PKCE S256 challenge stored server-side with short TTL.
- Strict host allowlists, global DNS validation, and `follow_redirects=False` on token/userinfo calls.
- Account matching requires verified email (`email_verified=True` on Google; `default_email` on Yandex ID).
- Inactive accounts are never signed in or reactivated through OAuth.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from app.core.config import settings
from app.integrations.oauth.network import (
    OAuthNetworkError,
    ResolverCallable,
    default_dns_resolver,
    post_oauth_form,
    validate_oauth_url,
)

STATE_TTL_SECONDS = 600
MAX_PENDING_STATES = 4096

GOOGLE_AUTH_CALLBACK_PATH = "/web/auth/oauth/google/callback"
YANDEX_AUTH_CALLBACK_PATH = "/web/auth/oauth/yandex/callback"

_USERNAME_CLEAN_RE = re.compile(r"[^a-z0-9._-]+")


class SocialAuthError(RuntimeError):
    """Sanitized, value-safe error raised during OAuth sign-in or registration."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class SocialAuthProviderSpec:
    provider_id: str
    authorize_url: str
    token_url: str
    userinfo_url: str
    callback_path: str
    scope: str
    allowed_hosts: tuple[str, ...]


SOCIAL_AUTH_SPECS: dict[str, SocialAuthProviderSpec] = {
    "google": SocialAuthProviderSpec(
        provider_id="google",
        authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
        token_url="https://oauth2.googleapis.com/token",
        userinfo_url="https://openidconnect.googleapis.com/v1/userinfo",
        callback_path=GOOGLE_AUTH_CALLBACK_PATH,
        scope="openid email profile",
        allowed_hosts=("oauth2.googleapis.com", "openidconnect.googleapis.com"),
    ),
    "yandex": SocialAuthProviderSpec(
        provider_id="yandex",
        authorize_url="https://oauth.yandex.ru/authorize",
        token_url="https://oauth.yandex.ru/token",
        userinfo_url="https://login.yandex.ru/info?format=json",
        callback_path=YANDEX_AUTH_CALLBACK_PATH,
        scope="login:email",
        allowed_hosts=("oauth.yandex.ru", "login.yandex.ru"),
    ),
}


@dataclass(frozen=True)
class SocialAuthPendingState:
    state_token: str
    provider_id: str
    browser_session_id: str
    code_verifier: str
    code_challenge: str
    redirect_uri: str
    next_target: str | None
    mode: str
    expires_at: datetime


@dataclass(frozen=True)
class SocialAuthIdentity:
    provider_id: str
    email: str
    preferred_username: str
    display_name: str


def _generate_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


class SocialAuthStateStore:
    """Bounded in-memory single-use state store for unauthenticated OAuth login/registration."""

    def __init__(self, *, max_entries: int = MAX_PENDING_STATES) -> None:
        self._records: dict[str, SocialAuthPendingState] = {}
        self._max_entries = max_entries

    def _prune(self, now: datetime) -> None:
        expired = [k for k, v in self._records.items() if now >= v.expires_at]
        for k in expired:
            self._records.pop(k, None)
        while len(self._records) >= self._max_entries:
            oldest = next(iter(self._records))
            self._records.pop(oldest, None)

    def issue(
        self,
        *,
        provider_id: str,
        browser_session_id: str,
        redirect_uri: str,
        next_target: str | None = None,
        mode: str = "login",
        now: datetime | None = None,
    ) -> SocialAuthPendingState:
        if provider_id not in SOCIAL_AUTH_SPECS or not browser_session_id:
            raise SocialAuthError("invalid_state")
        current = now or datetime.now(timezone.utc)
        self._prune(current)
        token = secrets.token_urlsafe(32)
        verifier, challenge = _generate_pkce_pair()
        pending = SocialAuthPendingState(
            state_token=token,
            provider_id=provider_id,
            browser_session_id=browser_session_id,
            code_verifier=verifier,
            code_challenge=challenge,
            redirect_uri=redirect_uri,
            next_target=next_target,
            mode="register" if mode == "register" else "login",
            expires_at=current + timedelta(seconds=STATE_TTL_SECONDS),
        )
        self._records[token] = pending
        return pending

    def consume(
        self,
        state_token: str,
        *,
        provider_id: str,
        browser_session_id: str,
        now: datetime | None = None,
    ) -> SocialAuthPendingState:
        if not isinstance(state_token, str) or not state_token.strip():
            raise SocialAuthError("invalid_state")
        current = now or datetime.now(timezone.utc)
        pending = self._records.pop(state_token.strip(), None)
        if pending is None:
            raise SocialAuthError("invalid_state")
        if current >= pending.expires_at:
            raise SocialAuthError("state_expired")
        if pending.provider_id != provider_id or pending.browser_session_id != browser_session_id:
            raise SocialAuthError("invalid_state")
        return pending


social_auth_state_store = SocialAuthStateStore()


def _str_setting(name: str) -> str:
    return str(getattr(settings, name, "") or "").strip()


def _secret_setting(name: str) -> str:
    raw = getattr(settings, name, None)
    if raw is None:
        return ""
    if hasattr(raw, "get_secret_value"):
        return str(raw.get_secret_value() or "").strip()
    return str(raw).strip()


def _auth_redirect_uri(callback_path: str) -> str | None:
    base = _str_setting("PUBLIC_BASE_URL").rstrip("/")
    if not base:
        return None
    try:
        parsed = urlsplit(base)
        port = parsed.port
    except ValueError:
        return None
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or "?" in base
        or "#" in base
        or any(ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in base)
        or port == 0
    ):
        return None
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        return None
    return base + callback_path


def _auth_client_credentials(provider_id: str) -> tuple[str, str]:
    """Resolve (client_id, client_secret) strictly as a matched pair."""
    if provider_id == "google":
        cid = _str_setting("GOOGLE_AUTH_CLIENT_ID")
        csec = _secret_setting("GOOGLE_AUTH_CLIENT_SECRET")
        return (cid, csec) if (cid and csec) else ("", "")
    if provider_id == "yandex":
        auth_id = _str_setting("YANDEX_AUTH_CLIENT_ID")
        auth_secret = _secret_setting("YANDEX_AUTH_CLIENT_SECRET")
        if auth_id or auth_secret:
            # Never mix a partial YANDEX_AUTH_* setting with YANDEX_DISK_* credentials.
            return (auth_id, auth_secret) if (auth_id and auth_secret) else ("", "")
        disk_id = _str_setting("YANDEX_DISK_CLIENT_ID")
        disk_secret = _secret_setting("YANDEX_DISK_CLIENT_SECRET")
        return (disk_id, disk_secret) if (disk_id and disk_secret) else ("", "")
    return "", ""


def social_auth_configured(provider_id: str) -> bool:
    spec = SOCIAL_AUTH_SPECS.get(provider_id)
    if spec is None:
        return False
    cid, csec = _auth_client_credentials(provider_id)
    return bool(cid and csec and _auth_redirect_uri(spec.callback_path))


def google_auth_configured() -> bool:
    return social_auth_configured("google")


def yandex_auth_configured() -> bool:
    return social_auth_configured("yandex")


def start_social_auth(
    *,
    provider_id: str,
    browser_session_id: str,
    next_target: str | None = None,
    mode: str = "login",
    store: SocialAuthStateStore = social_auth_state_store,
) -> str:
    spec = SOCIAL_AUTH_SPECS.get(provider_id)
    if spec is None:
        raise SocialAuthError("unsupported_provider")
    cid, csec = _auth_client_credentials(provider_id)
    redirect_uri = _auth_redirect_uri(spec.callback_path)
    if not cid or not csec or redirect_uri is None:
        raise SocialAuthError("not_configured")
    pending = store.issue(
        provider_id=provider_id,
        browser_session_id=browser_session_id,
        redirect_uri=redirect_uri,
        next_target=next_target,
        mode=mode,
    )
    params = {
        "response_type": "code",
        "client_id": cid,
        "redirect_uri": redirect_uri,
        "scope": spec.scope,
        "state": pending.state_token,
        "code_challenge": pending.code_challenge,
        "code_challenge_method": "S256",
    }
    if provider_id == "google":
        params["prompt"] = "select_account"
    elif provider_id == "yandex":
        params["force_confirm"] = "yes"
    return f"{spec.authorize_url}?{urlencode(params)}"


def sanitize_username_base(preferred: str, email: str) -> str:
    raw = (preferred or "").strip().lower() or email.split("@", 1)[0].strip().lower()
    cleaned = _USERNAME_CLEAN_RE.sub("_", raw).strip("._-")[:42]
    if len(cleaned) < 3:
        fallback = _USERNAME_CLEAN_RE.sub("_", email.split("@", 1)[0].lower()).strip("._-")[:42]
        cleaned = fallback if len(fallback) >= 3 else f"user_{secrets.token_hex(3)}"
    return cleaned


async def exchange_social_identity(
    *,
    provider_id: str,
    browser_session_id: str,
    state: str,
    code: str,
    cancelled: bool,
    store: SocialAuthStateStore = social_auth_state_store,
    http_client: httpx.AsyncClient | None = None,
    resolver: ResolverCallable = default_dns_resolver,
) -> tuple[SocialAuthIdentity, SocialAuthPendingState]:
    spec = SOCIAL_AUTH_SPECS.get(provider_id)
    if spec is None:
        raise SocialAuthError("unsupported_provider")
    pending = store.consume(state, provider_id=provider_id, browser_session_id=browser_session_id)
    if cancelled:
        raise SocialAuthError("cancelled")
    clean_code = (code or "").strip()
    if not 1 <= len(clean_code) <= 4096 or any(not 33 <= ord(ch) <= 126 for ch in clean_code):
        raise SocialAuthError("invalid_code")

    cid, csec = _auth_client_credentials(provider_id)
    redirect_uri = _auth_redirect_uri(spec.callback_path)
    if not cid or not csec or redirect_uri is None or pending.redirect_uri != redirect_uri:
        raise SocialAuthError("invalid_state")

    try:
        status_code, token_data = await post_oauth_form(
            spec.token_url,
            data={
                "grant_type": "authorization_code",
                "code": clean_code,
                "client_id": cid,
                "client_secret": csec,
                "redirect_uri": redirect_uri,
                "code_verifier": pending.code_verifier,
            },
            allowed_hosts=spec.allowed_hosts,
            http_client=http_client,
            resolver=resolver,
        )
    except (OAuthNetworkError, httpx.HTTPError, OSError, TimeoutError) as exc:
        raise SocialAuthError("token_exchange_failed") from exc
    if status_code != 200:
        raise SocialAuthError("token_exchange_failed")
    access_token = str(token_data.get("access_token") or "").strip()
    if not access_token or len(access_token) > 4096 or any(not 33 <= ord(ch) <= 126 for ch in access_token):
        raise SocialAuthError("invalid_token")

    auth_header = f"OAuth {access_token}" if provider_id == "yandex" else f"Bearer {access_token}"
    try:
        validate_oauth_url(spec.userinfo_url, allowed_hosts=spec.allowed_hosts, resolver=resolver)
        if http_client is not None:
            info_resp = await http_client.get(
                spec.userinfo_url,
                headers={"Authorization": auth_header, "Accept": "application/json"},
                follow_redirects=False,
                timeout=15.0,
            )
        else:
            async with httpx.AsyncClient(follow_redirects=False, timeout=15.0, verify=True) as client:
                info_resp = await client.get(
                    spec.userinfo_url,
                    headers={"Authorization": auth_header, "Accept": "application/json"},
                )
    except (OAuthNetworkError, httpx.HTTPError, OSError, TimeoutError) as exc:
        raise SocialAuthError("userinfo_failed") from exc
    if info_resp.status_code != 200:
        raise SocialAuthError("userinfo_failed")
    try:
        profile = info_resp.json()
    except ValueError as exc:
        raise SocialAuthError("userinfo_failed") from exc
    if not isinstance(profile, dict):
        raise SocialAuthError("userinfo_failed")

    if provider_id == "google":
        if profile.get("email_verified") is not True:
            raise SocialAuthError("email_not_verified")
        email = str(profile.get("email") or "").strip().lower()
        display_name = str(profile.get("name") or profile.get("given_name") or email.split("@", 1)[0]).strip()[:80]
        preferred = str(profile.get("given_name") or email.split("@", 1)[0]).strip()
    else:
        email = str(profile.get("default_email") or "").strip().lower()
        display_name = str(profile.get("real_name") or profile.get("display_name") or email.split("@", 1)[0]).strip()[:80]
        preferred = str(profile.get("login") or email.split("@", 1)[0]).strip()

    if not email or "@" not in email or len(email) > 100 or any(ord(ch) < 32 for ch in email):
        raise SocialAuthError("email_unavailable")

    return (
        SocialAuthIdentity(
            provider_id=provider_id,
            email=email,
            preferred_username=sanitize_username_base(preferred, email),
            display_name=display_name or email,
        ),
        pending,
    )
