"""1-click OAuth 2.0 sign-in and registration via Google and Yandex ID (P23-T18).

Security invariants:
- Single-use browser-session-bound `state` + PKCE S256 challenge stored server-side with short TTL.
- Strict host allowlists, global DNS validation, and `follow_redirects=False` on token/userinfo calls.
- Provider subject identifies the account; email is contact/registration data, never a binding key.
- Inactive accounts are never signed in or reactivated through OAuth.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from dataclasses import dataclass, field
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
WIDGET_TTL_SECONDS = 300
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
        scope="login:email login:info login:avatar",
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
    client_id: str = ""
    link_user_id: int | None = None
    link_nonce: str | None = None
    resume_provider_id: str | None = None
    widget: bool = False
    widget_nonce: str | None = field(default=None, repr=False)
    widget_challenge: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class SocialAuthIdentity:
    provider_id: str
    subject: str
    email: str | None
    preferred_username: str
    display_name: str = field(repr=False)
    avatar_id: str | None = field(default=None, repr=False)
    google_photo_url: str | None = field(default=None, repr=False)


def _generate_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


class SocialAuthStateStore:
    """Bounded single-use states for sign-in, registration, linking and local challenges."""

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
        client_id: str = "",
        link_user_id: int | None = None,
        link_nonce: str | None = None,
        resume_provider_id: str | None = None,
        widget: bool = False,
        widget_challenge: str | None = None,
        now: datetime | None = None,
    ) -> SocialAuthPendingState:
        if provider_id not in SOCIAL_AUTH_SPECS or not browser_session_id:
            raise SocialAuthError("invalid_state")
        if (
            mode not in {"login", "register", "link", "challenge", "reauth", "resume", "owner"}
            or (mode == "owner" and (provider_id != "google" or widget))
            or (widget and mode in {"challenge", "resume"})
            or (widget and mode == "reauth") != bool(widget_challenge)
            or (mode in {"link", "challenge", "reauth", "resume", "owner"}) != bool(link_user_id)
            or (mode in {"link", "resume"}) != bool(link_nonce)
            or (mode == "reauth") != bool(resume_provider_id)
            or (
                resume_provider_id
                and (resume_provider_id not in SOCIAL_AUTH_SPECS or resume_provider_id == provider_id)
            )
        ):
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
            mode=mode,
            client_id=client_id,
            link_user_id=link_user_id,
            link_nonce=link_nonce,
            resume_provider_id=resume_provider_id,
            widget=widget,
            widget_nonce=secrets.token_urlsafe(32) if widget and provider_id == "google" else None,
            widget_challenge=widget_challenge,
            expires_at=current
            + timedelta(seconds=WIDGET_TTL_SECONDS if widget or mode == "resume" else STATE_TTL_SECONDS),
        )
        self._records[token] = pending
        return pending

    def lookup(self, state_token: str, browser_session_id: str) -> SocialAuthPendingState | None:
        """Preview a browser-local challenge or callback channel, never grant access."""
        pending = self._records.get(state_token)
        if (
            pending
            and pending.browser_session_id == browser_session_id
            and datetime.now(timezone.utc) < pending.expires_at
        ):
            return pending
        return None

    def invalidate_browser(self, browser_session_id: str) -> None:
        for token, pending in tuple(self._records.items()):
            if pending.browser_session_id == browser_session_id:
                self._records.pop(token, None)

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


def widget_origins() -> tuple[str, str] | None:
    """Keep third-party SDKs off the application host, including its cookies."""
    base = _auth_redirect_uri("")
    if not base:
        return None
    frame = _str_setting("SOCIAL_WIDGET_ORIGIN").rstrip("/")
    if not frame and base == "http://localhost":
        frame = "http://127.0.0.1"
    # Only canonical host origins may be embedded in a CSP directive.
    if not all(re.fullmatch(r"https?://[a-z0-9.-]+(?::[0-9]{1,5})?", url) for url in (base, frame)):
        return None
    app_url, sdk_url = urlsplit(base), urlsplit(frame)
    try:
        if not sdk_url.port and ":" in sdk_url.netloc:
            return None
    except ValueError:
        return None
    if app_url.hostname.rstrip(".") == sdk_url.hostname.rstrip("."):
        return None
    if sdk_url.scheme != "https" and (base, frame) != ("http://localhost", "http://127.0.0.1"):
        return None
    return base, frame


def _auth_client_credentials(provider_id: str) -> tuple[str, str]:
    """Resolve (client_id, client_secret) strictly as a matched pair."""
    if provider_id == "google":
        cid = _str_setting("GOOGLE_AUTH_CLIENT_ID")
        csec = _secret_setting("GOOGLE_AUTH_CLIENT_SECRET")
        return (cid, csec) if (cid and csec) else ("", "")
    if provider_id == "yandex":
        auth_id = _str_setting("YANDEX_AUTH_CLIENT_ID")
        auth_secret = _secret_setting("YANDEX_AUTH_CLIENT_SECRET")
        # Sign-in needs its own registered callback and may not borrow Disk consent.
        return (auth_id, auth_secret) if (auth_id and auth_secret) else ("", "")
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
    link_user_id: int | None = None,
    link_nonce: str | None = None,
    resume_provider_id: str | None = None,
    widget: bool = False,
    widget_challenge: str | None = None,
    store: SocialAuthStateStore = social_auth_state_store,
) -> str | dict[str, Any]:
    spec = SOCIAL_AUTH_SPECS.get(provider_id)
    if spec is None or mode in {"challenge", "resume"}:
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
        client_id=cid,
        link_user_id=link_user_id,
        link_nonce=link_nonce,
        resume_provider_id=resume_provider_id,
        widget=widget,
        widget_challenge=widget_challenge,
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
    if widget:
        payload = {"provider_id": provider_id, "state": pending.state_token, "client_id": cid}
        if provider_id == "google":
            return {**payload, "nonce": pending.widget_nonce}
        return {**payload, "params": params}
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
    if pending.mode in {"challenge", "resume"} or (provider_id == "google" and pending.widget):
        raise SocialAuthError("invalid_state")
    if cancelled:
        raise SocialAuthError("cancelled")
    clean_code = (code or "").strip()
    if not 1 <= len(clean_code) <= 4096 or any(not 33 <= ord(ch) <= 126 for ch in clean_code):
        raise SocialAuthError("invalid_code")

    cid, csec = _auth_client_credentials(provider_id)
    redirect_uri = _auth_redirect_uri(spec.callback_path)
    if not cid or not csec or redirect_uri is None or pending.redirect_uri != redirect_uri or pending.client_id != cid:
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

    return _identity_from_profile(profile, pending, (access_token, clean_code, csec)), pending


def _identity_from_profile(
    profile: dict, pending: SocialAuthPendingState, private: tuple[str, ...]
) -> SocialAuthIdentity:
    from app.services.auth.google_portrait import google_photo_url
    from app.services.auth.yandex_profile import avatar_id, profile_name

    # Drop reflected credentials before truncating, normalizing or deriving any
    # persistent account field, including the username and workspace title.
    provider_id = pending.provider_id
    profile = {
        key: value
        for key, value in profile.items()
        if not isinstance(value, str) or not any(secret in value for secret in private)
    }
    portrait = google_photo = None
    if provider_id == "google":
        subject = profile.get("sub")
        email = profile.get("email") if profile.get("email_verified") is True else None
        preferred = profile.get("given_name")
        display_name = profile_name(
            {"display_name": profile.get("name"), "first_name": preferred, "last_name": profile.get("family_name")}
        )
        google_photo = google_photo_url(profile)
    else:
        # The user ID is stable across apps; psuid is client-specific.
        if profile.get("client_id") != pending.client_id:
            raise SocialAuthError("invalid_provider_identity")
        subject = profile.get("id")
        email = profile.get("default_email")
        preferred = profile.get("login")
        display_name = profile_name(profile)
        portrait = avatar_id(profile)

    if (
        not isinstance(subject, str)
        or not 1 <= len(subject) <= 255
        or any(not 33 <= ord(ch) <= 126 for ch in subject)
        or (provider_id == "yandex" and not subject.isdecimal())
    ):
        raise SocialAuthError("invalid_provider_identity")

    email = email.strip().lower() if isinstance(email, str) else None
    if email:
        from email_validator import EmailNotValidError, validate_email

        try:
            email = validate_email(email, check_deliverability=False).normalized.lower()
        except EmailNotValidError:
            email = None
        if email and len(email) > 100:
            email = None
    if (pending.mode == "register" or pending.widget_nonce) and not email:
        raise SocialAuthError("email_not_verified" if provider_id == "google" else "email_unavailable")
    name = preferred.strip() if isinstance(preferred, str) else ""
    display = display_name.strip()[:80] if isinstance(display_name, str) else ""
    return SocialAuthIdentity(
        provider_id=provider_id,
        subject=subject,
        email=email,
        preferred_username=sanitize_username_base(name, email or "user@invalid"),
        display_name=display if not any(secret in display for secret in private) else "",
        avatar_id=portrait,
        google_photo_url=google_photo,
    )


async def social_signin_profiles(user_id: int) -> list[dict[str, Any]]:
    """Project only the caller's linked provider slots and public configuration flags."""
    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.models import SocialAuthBinding, User

    if type(user_id) is not int or user_id <= 0:
        return []
    async with async_session_maker() as session:
        owner = await session.scalar(
            select(User.id).where(User.id == user_id, User.is_active.is_(True), User.role.has(codename="superuser"))
        )
        linked = set(
            (
                await session.scalars(select(SocialAuthBinding.provider_id).where(SocialAuthBinding.user_id == user_id))
            ).all()
        )
    return [
        {"id": provider, "label": label, "linked": provider in linked, "configured": configured}
        for provider, label in (("google", "Google"), ("yandex", "Яндекс ID"))
        if provider != "google" or owner is not None
        if (configured := social_auth_configured(provider)) or provider in linked
    ]
