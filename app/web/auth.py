"""Auth & onboarding pages: /login, /register, /invite, /logout.

Sessions: the access JWT lives in the server-side session cookie (the same
pattern sqladmin/dashboard use), never in a first-party JS variable. The UI
token is *not* a tenant claim — `TenantUIMiddleware` resolves workspaces from
`tenant_users` web memberships.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app.admin.csrf import ensure_session_id, issue_token, rotate_session_id, verify_request_token
from app.core.hashing import verify_password
from app.models import Role, User
from app.models.managers.tenant_manager import (
    TenantInviteManager,
    tenants,
)
from app.services.user.auth import authenticate
from app.services.user.login_protection import (
    LoginLocked,
    clear_login_failures,
    client_address,
    guard_login,
    record_login_failure,
)
from app.types import PlatformRoleType
from app.utils.token import create_tokens_pair

from .deps import add_flash, ensure_csrf, render
from .nav import NAV_ITEMS, PLANNER_SECTION
from .workspace_preference import remember_workspace, write_workspace_cookie

router = APIRouter()

_NO_STORE = {"Cache-Control": "private, no-store"}
_APP_HOME = "/web/"

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", name.strip().lower()).strip("-")[:40]
    return slug or "workspace"


async def _unique_slug(base: str) -> str:
    slug = base
    while await tenants.get(slug=slug) is not None:
        slug = f"{base}-{secrets.token_hex(2)}"
    return slug


async def _create_workspace(user: User, name: str, *, session=None) -> int:
    """New tenant owned by `user` (web membership, role=owner). Returns tenant_id."""
    tenant = await tenants.create_owned_workspace(
        user_id=user.id,
        name=name.strip()[:100] or f"{user.username}'s workspace",
        slug=await _unique_slug(_slugify(name or user.username)),
        session=session,
    )
    return tenant.id


def _user_id_of(request: Request) -> int:
    return request.state.web_user.id


# ---------------------------------------------------------------- login ----


def _login_target(raw: str | None) -> str | None:
    # Return only to known pages, never replay a fragment or a submitted action.
    if raw in ("/", "/web", "/web/", "/app", "/app/"):
        return _APP_HOME
    # The onboarding route accepts only the generated invite identifier here.
    # Other queries still cannot be replayed after authentication.
    if raw and re.fullmatch(r"/(?:web/)?invite(?:\?code=[A-Za-z0-9]{4}-[A-Za-z0-9]{4})?", raw):
        return raw
    if raw and "#" not in raw and "?" not in raw:
        path = raw.removesuffix("/")
        for item in (*NAV_ITEMS, PLANNER_SECTION):
            if path in (item.href, item.href.removeprefix("/web")):
                return item.href if path.startswith("/web/") else path
        if path in ("/settings", "/web/settings"):
            return path
    return None


def _social_auth_flags(request: Request) -> dict[str, bool | str]:
    from app.services.auth.social_login import yandex_auth_configured

    return {
        "csrf": issue_token(request),
        "yandex_auth_configured": yandex_auth_configured(),
    }


@router.get("/login")
async def login_page(request: Request):
    target = _login_target(request.query_params.get("next"))
    if getattr(request.state, "web_user", None) is not None:
        return RedirectResponse(target or _APP_HOME, status_code=302, headers=_NO_STORE)
    return render(request, "web/login.html", next=target, **_social_auth_flags(request))


@router.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form(""),
    token: str = Form("", alias="_csrf"),
):
    if not verify_request_token(request, token):
        return render(
            request,
            "web/login.html",
            next=_login_target(next),
            status_code=403,
            error="Сессия истекла, попробуйте ещё раз",
            **_social_auth_flags(request),
        )
    # The budget is shared with the console and the API and stored in the
    # database: a new cookie does not hand the visitor another attempt.
    address = client_address(request)
    try:
        await guard_login(username, address)
    except LoginLocked:
        return render(
            request,
            "web/login.html",
            next=_login_target(next),
            status_code=400,
            error="Неверный логин или пароль",
            **_social_auth_flags(request),
        )
    try:
        user = await authenticate(username, password, verify_password)
    except Exception:
        # `authenticate` answers 400 for wrong credentials, inactive users and the
        # same generic message for both; the page only needs one generic message too.
        await record_login_failure(username, address)
        return render(
            request,
            "web/login.html",
            next=_login_target(next),
            status_code=400,
            error="Неверный логин или пароль",
            **_social_auth_flags(request),
        )
    await clear_login_failures(username)
    tokens = create_tokens_pair(subject=str(user.id))
    request.session["token"] = tokens["access_token"]
    _remember_recent_auth(request, user.id)
    request.session.pop("app_tenant_id", None)
    request.session.pop("_flashes", None)
    request.session.pop("evidence_context", None)
    return RedirectResponse(_login_target(next) or _APP_HOME, status_code=302, headers=_NO_STORE)


@router.post("/logout")
async def logout(request: Request, token: str = Form("", alias="_csrf")):
    response = RedirectResponse("/login", status_code=302, headers=_NO_STORE)
    if ensure_csrf(request, token):
        user = getattr(request.state, "web_user", None)
        last_tid = request.session.get("app_tenant_id") or getattr(request.state, "tenant_id", None)
        if user is not None and type(getattr(user, "id", None)) is int and type(last_tid) is int and last_tid > 0:
            write_workspace_cookie(request, response, user.id, last_tid)
        request.session.pop("token", None)
        # A hint in the signed session only permits starting OAuth. It never authenticates.
        if _owner(user):
            request.session[_OWNER_HINT] = user.id
        else:
            request.session.pop(_OWNER_HINT, None)
        _invalidate_social_auth(request)
        rotate_session_id(request)
        request.session.pop(_RECENT_AUTH_KEY, None)
        request.session.pop("app_tenant_id", None)
        request.session.pop("_flashes", None)
        request.session.pop("evidence_context", None)
    return response


# ------------------------------------------------------------ register ----


@router.get("/register")
async def register_page(request: Request):
    if getattr(request.state, "web_user", None) is not None:
        return RedirectResponse(_APP_HOME, status_code=302, headers=_NO_STORE)
    return render(request, "web/register.html", **_social_auth_flags(request))


@router.post("/register")
async def register_submit(
    request: Request,
    username: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    workspace: str = Form(""),
    token: str = Form("", alias="_csrf"),
):
    if not verify_request_token(request, token):
        return render(
            request,
            "web/register.html",
            status_code=403,
            error="Сессия истекла, попробуйте ещё раз",
            **_social_auth_flags(request),
        )
    errors = []
    if len(username) < 3 or len(username) > 50:
        errors.append("Имя пользователя — от 3 до 50 символов")
    if len(password) < 8:
        errors.append("Пароль — не короче 8 символов")
    if await User.objects.get_by_username_or_email(username) is not None:
        errors.append("Такое имя пользователя уже занято")
    if await User.objects.email_exists_ci(email):
        errors.append("Такой e-mail уже зарегистрирован")
    if errors:
        return render(
            request,
            "web/register.html",
            status_code=400,
            error="; ".join(errors),
            form={"username": username, "email": email, "workspace": workspace},
            **_social_auth_flags(request),
        )

    viewer = await Role.objects.get(codename=PlatformRoleType.USER.value)
    if viewer is None:
        return render(
            request,
            "web/register.html",
            status_code=500,
            error="Не настроены роли — обратитесь к оператору",
            **_social_auth_flags(request),
        )
    from sqlalchemy.exc import IntegrityError

    from app.core.database import async_session_maker
    from app.models.managers.tenant_manager import PlanLimitError

    try:
        async with async_session_maker() as session, session.begin():
            user = await User.objects.create_user(
                username=username, email=email, password=password, role_id=viewer.id, session=session
            )
            tenant_id = await _create_workspace(user, workspace or username, session=session)
    except PlanLimitError as error:
        return render(request, "web/register.html", status_code=409, error=str(error), **_social_auth_flags(request))
    except IntegrityError:
        return render(
            request,
            "web/register.html",
            status_code=409,
            error="Не удалось зарегистрироваться. Проверьте имя и адрес.",
            **_social_auth_flags(request),
        )
    tokens = create_tokens_pair(subject=str(user.id))
    request.session["token"] = tokens["access_token"]
    _remember_recent_auth(request, user.id)
    add_flash(request, "success", "Workspace создан. Добавьте первый источник, когда будете готовы.")
    return remember_workspace(
        request, RedirectResponse(_APP_HOME, status_code=302, headers=_NO_STORE), user.id, tenant_id
    )


# -------------------------------------------------------------- invite ----


@router.get("/invite")
async def invite_page(request: Request):
    needs_workspace = not getattr(request.state, "memberships", [])
    # An invite link carries its code; the person only confirms joining.
    code = request.query_params.get("code", "").strip().upper()[:32]
    return render(request, "web/invite.html", needs_workspace=needs_workspace, code=code)


@router.post("/invite")
async def invite_submit(request: Request, code: str = Form(...), token: str = Form("", alias="_csrf")):
    if not ensure_csrf(request, token):
        return render(request, "web/invite.html", status_code=403, error="Сессия истекла, попробуйте ещё раз")
    result = await TenantInviteManager().redeem_web(code=code.strip().upper(), user_id=_user_id_of(request))
    if result["status"] == "invalid":
        return render(
            request,
            "web/invite.html",
            status_code=400,
            error="Код не найден, истёк или уже использован",
            needs_workspace=not request.state.memberships,
        )
    if result["status"] == "no_seat":
        # The workspace is at its tier's team limit. Said as a page, not a 500:
        # the code was valid and the person is already signed in, so there is
        # nothing for them to fix but wait for a seat.
        return render(
            request,
            "web/invite.html",
            status_code=409,
            error=result["reason"],
            needs_workspace=not request.state.memberships,
        )
    add_flash(request, "success", "Вы присоединены к workspace.")
    return remember_workspace(
        request,
        RedirectResponse(_APP_HOME, status_code=302, headers=_NO_STORE),
        _user_id_of(request),
        result["tenant_id"],
    )


# --------------------------------------------------- extra workspaces ----


@router.post("/workspaces/new")
async def new_workspace(request: Request, name: str = Form(""), token: str = Form("", alias="_csrf")):
    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse("/invite", status_code=302, headers=_NO_STORE)
    from app.models.managers.tenant_manager import PlanLimitError

    try:
        tenant_id = await _create_workspace(request.state.web_user, name)
    except PlanLimitError as error:
        add_flash(request, "error", str(error))
        return RedirectResponse("/invite", status_code=302, headers=_NO_STORE)
    add_flash(request, "success", "Workspace создан.")
    return remember_workspace(
        request, RedirectResponse(_APP_HOME, status_code=302, headers=_NO_STORE), _user_id_of(request), tenant_id
    )


@router.post("/workspaces/select")
async def select_workspace(request: Request, tenant_id: int = Form(...), token: str = Form("", alias="_csrf")):
    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз")
        return RedirectResponse(_APP_HOME, status_code=302, headers=_NO_STORE)
    if any(m.tenant_id == tenant_id for m in request.state.memberships):
        request.session.pop("evidence_context", None)
        return remember_workspace(
            request,
            RedirectResponse(_APP_HOME, status_code=302, headers=_NO_STORE),
            _user_id_of(request),
            tenant_id,
        )
    return RedirectResponse(_APP_HOME, status_code=302, headers=_NO_STORE)


# ------------------------------------------------------- social oauth ----

_OWNER_HINT = "_owner_return"
_AUTH_BROWSER_KEY = "_auth_oauth_browser"
_RECENT_AUTH_KEY = "_social_recent_auth"
_RECENT_AUTH_SECONDS = 600
_ACCOUNT_SECURITY = "/web/settings?tab=account#account-security"
_OAUTH_HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}


def _invalidate_social_auth(request: Request) -> None:
    from app.services.auth.social_login import social_auth_state_store

    request.session.pop("_widget_continue", None)
    request.session.pop("_widget_completion", None)
    browser_id = request.session.pop(_AUTH_BROWSER_KEY, None)
    if isinstance(browser_id, str):
        social_auth_state_store.invalidate_browser(browser_id)


def _remember_recent_auth(request: Request, user_id: int) -> None:
    _invalidate_social_auth(request)
    rotate_session_id(request)
    request.session[_RECENT_AUTH_KEY] = {"uid": user_id, "at": int(time.time()), "nonce": secrets.token_urlsafe(32)}


def recent_auth_nonce(request: Request) -> str | None:
    user = getattr(request.state, "web_user", None)
    marker = request.session.get(_RECENT_AUTH_KEY)
    if not getattr(user, "is_active", False) or not isinstance(marker, dict):
        return None
    issued = marker.get("at")
    nonce = marker.get("nonce")
    if (
        marker.get("uid") == user.id
        and type(issued) is int
        and 0 <= time.time() - issued < _RECENT_AUTH_SECONDS
        and isinstance(nonce, str)
        and len(nonce) >= 32
    ):
        return nonce
    return None


async def _unique_username(base: str) -> str:
    candidate = base[:50]
    while await User.objects.get_by_username_or_email(candidate) is not None:
        candidate = f"{base[:43]}_{secrets.token_hex(3)}"
    return candidate


def _auth_browser(request: Request) -> str:
    browser_id = request.session.get(_AUTH_BROWSER_KEY)
    if not isinstance(browser_id, str) or len(browser_id) < 32:
        # Concurrent bootstrap requests from one page share the existing CSRF
        # session. Its rotation on login also rotates this browser binding.
        browser_id = hashlib.sha256(("social:" + ensure_session_id(request)).encode()).hexdigest()
        request.session[_AUTH_BROWSER_KEY] = browser_id
    return browser_id


def _owner(user):
    return bool(getattr(user, "is_active", False) and getattr(user, "is_superuser", False) is True)


@router.get("/auth/oauth/google/owner")
async def google_owner_return(request: Request):
    """Private bookmark for a browser previously signed in as the platform owner."""
    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.models import SocialAuthBinding

    owner_id = request.session.get(_OWNER_HINT)
    if getattr(request.state, "web_user", None) is not None or type(owner_id) is not int:
        return Response(status_code=404, headers=_OAUTH_HEADERS)
    async with async_session_maker() as session:
        binding = await session.scalar(
            select(SocialAuthBinding.id)
            .join(User, User.id == SocialAuthBinding.user_id)
            .where(
                User.id == owner_id,
                User.is_active.is_(True),
                User.role.has(codename="superuser"),
                SocialAuthBinding.provider_id == "google",
            )
        )
    if binding is None:
        return Response(status_code=404, headers=_OAUTH_HEADERS)
    return _begin_social_auth(request, "google", "owner", owner_id=owner_id)


def _begin_social_auth(request, provider_id, mode, *, next_target=None, resume_provider_id=None, owner_id=None):
    from app.services.auth.social_login import SocialAuthError, start_social_auth

    if (
        "google" in (provider_id, resume_provider_id)
        and mode != "owner"
        and not _owner(getattr(request.state, "web_user", None))
    ):
        return Response(status_code=403, headers=_OAUTH_HEADERS)
    try:
        authorize_url = start_social_auth(
            provider_id=provider_id,
            browser_session_id=_auth_browser(request),
            next_target=next_target,
            mode=mode,
            link_user_id=request.state.web_user.id if mode in {"link", "reauth"} else owner_id,
            link_nonce=recent_auth_nonce(request) if mode == "link" else None,
            resume_provider_id=resume_provider_id,
        )
    except SocialAuthError:
        fallback = (
            _ACCOUNT_SECURITY if mode in {"link", "reauth"} else "/web/register" if mode == "register" else "/web/login"
        )
        return _oauth_error(request, "Вход через внешний сервис пока недоступен.", fallback)
    return RedirectResponse(authorize_url, status_code=303, headers=_OAUTH_HEADERS)


async def _confirm_link(request, provider_id, *, error=None):
    from app.services.auth.social_login import social_auth_state_store, social_signin_profiles

    user = request.state.web_user
    profiles = await social_signin_profiles(user.id)
    target = next((p for p in profiles if p["id"] == provider_id and p["configured"] and not p["linked"]), None)
    if not target:
        return _oauth_error(request, "Этот способ входа уже подключён или недоступен.", _ACCOUNT_SECURITY)
    challenge = social_auth_state_store.issue(
        browser_session_id=_auth_browser(request),
        provider_id=provider_id,
        mode="challenge",
        redirect_uri="",
        link_user_id=user.id,
    )
    response = render(
        request,
        "web/social_reauth.html",
        target=target,
        providers=[p for p in profiles if p["linked"] and p["configured"]],
        csrf=issue_token(request),
        challenge=challenge.state_token,
        error=error,
        status_code=400 if error else 200,
    )
    response.headers.update(_OAUTH_HEADERS)
    return response


@router.post("/auth/oauth/{provider_id}/start")
async def social_oauth_start(
    request: Request,
    provider_id: str,
    next: str = Form(""),
    mode: str = Form("login"),
    token: str = Form("", alias="_csrf"),
):
    user = getattr(request.state, "web_user", None)
    fallback = _ACCOUNT_SECURITY if mode == "link" else "/web/register" if mode == "register" else "/web/login"
    if not verify_request_token(request, token) or mode not in {"login", "register", "link"}:
        return _oauth_error(request, "Сессия истекла, попробуйте ещё раз.", fallback)
    if provider_id == "google" and (mode != "link" or not _owner(user)):
        return Response(status_code=403, headers=_OAUTH_HEADERS)
    if mode == "link":
        if not getattr(user, "is_active", False):
            return _oauth_error(request, "Сначала войдите в аккаунт.", "/web/login")
        if not recent_auth_nonce(request):
            return await _confirm_link(request, provider_id)
    elif user is not None:
        return RedirectResponse(_APP_HOME, status_code=303, headers=_OAUTH_HEADERS)
    return _begin_social_auth(request, provider_id, mode, next_target=_login_target(next))


def _resume_link(request, provider_id):
    user = request.state.web_user
    _remember_recent_auth(request, user.id)
    return _begin_social_auth(request, provider_id, "link")


@router.post("/auth/oauth/{provider_id}/reauth")
async def social_link_reauth(
    request: Request,
    provider_id: str,
    challenge: str = Form(""),
    method: str = Form(""),
    password: str = Form(""),
    token: str = Form("", alias="_csrf"),
):
    from app.services.auth.social_login import SocialAuthError, social_auth_state_store, social_signin_profiles

    user = getattr(request.state, "web_user", None)
    if "google" in (provider_id, method) and not _owner(user):
        return Response(status_code=403, headers=_OAUTH_HEADERS)
    expired = "Подтверждение истекло. Начните подключение заново."
    if not verify_request_token(request, token) or not getattr(user, "is_active", False):
        return _oauth_error(request, expired, _ACCOUNT_SECURITY)
    try:
        pending = social_auth_state_store.consume(
            challenge, provider_id=provider_id, browser_session_id=request.session.get(_AUTH_BROWSER_KEY)
        )
    except SocialAuthError:
        return _oauth_error(request, expired, _ACCOUNT_SECURITY)
    if pending.mode != "challenge" or pending.link_user_id != user.id:
        return _oauth_error(request, expired, _ACCOUNT_SECURITY)

    if method != "password":
        profiles = await social_signin_profiles(user.id)
        if not any(p["id"] == method and p["configured"] and p["linked"] for p in profiles):
            return _oauth_error(request, "Выберите подключённый способ входа.", _ACCOUNT_SECURITY)
        return _begin_social_auth(request, method, "reauth", resume_provider_id=provider_id)

    address = client_address(request)
    try:
        await guard_login(user.username, address)
    except LoginLocked:
        return await _confirm_link(request, provider_id, error="Не удалось подтвердить пароль.")
    # A local username may look like another account's email. Reauthenticate
    # the signed-in actor without interpreting their username as an identifier.
    current = await User.objects.get(id=pending.link_user_id, is_active=True)
    if current is None:
        return _oauth_error(request, expired, _ACCOUNT_SECURITY)
    if not password or not verify_password(password, current.hashed_password):
        await record_login_failure(user.username, address)
        return await _confirm_link(request, provider_id, error="Не удалось подтвердить пароль.")
    await clear_login_failures(user.username)
    return _resume_link(request, provider_id)


def _oauth_error(request: Request, text: str, target: str) -> RedirectResponse:
    add_flash(request, "error", text)
    return RedirectResponse(target, status_code=303, headers=_OAUTH_HEADERS)


def _yandex_link_hint(request):
    return _oauth_error(
        request,
        "Войдите в свой аккаунт привычным способом. В настройках аккаунта откройте «Безопасность» и подключите Яндекс ID. Если аккаунта ещё нет, зарегистрируйтесь.",
        "/web/login?next=/web/settings",
    )


@router.get("/auth/widget-frame")
async def social_widget_frame(request: Request):
    from app.services.auth.social_login import widget_origins

    from .deps import templates

    origins = widget_origins()
    if not origins or str(request.base_url).rstrip("/") != origins[1]:
        return Response(status_code=404, headers=_OAUTH_HEADERS)
    return templates.TemplateResponse(
        request=request,
        name="web/social_widget_frame.html",
        context={"app_origin": origins[0], "widget_origin": origins[1]},
        headers={
            **_OAUTH_HEADERS,
            "Content-Security-Policy": f"frame-ancestors {origins[0]}; object-src 'none'; base-uri 'none'",
        },
    )


@router.post("/auth/oauth/{provider_id}/widget")
async def social_widget(
    request: Request,
    provider_id: str,
    mode: str = Form(""),
    next: str = Form(""),
    challenge: str = Form(""),
    token: str = Form("", alias="_csrf"),
):
    from app.services.auth.social_login import (
        SocialAuthError,
        social_auth_state_store,
        social_signin_profiles,
        start_social_auth,
    )

    def denied(code="invalid_state", status=403):
        return JSONResponse({"error": code}, status_code=status, headers=_OAUTH_HEADERS)

    if not verify_request_token(request, token) or mode not in {"login", "register", "link", "reauth"}:
        return denied()
    user = getattr(request.state, "web_user", None)
    if provider_id == "google" and (mode not in {"link", "reauth"} or not _owner(user)):
        return denied()
    browser = _auth_browser(request)
    actor_id = nonce = resume = None
    if mode in {"link", "reauth"}:
        if not getattr(user, "is_active", False):
            return denied()
        actor_id = user.id
        if mode == "link":
            nonce = recent_auth_nonce(request)
            if not nonce:
                return denied("reauth_required", 409)
        else:
            original = social_auth_state_store.lookup(challenge, browser)
            if not original or original.mode != "challenge" or original.link_user_id != actor_id:
                return denied()
            resume = original.provider_id
            if resume == "google" and not _owner(user):
                return denied()
            profiles = await social_signin_profiles(actor_id)
            if not any(p["linked"] and p["configured"] and p["id"] == provider_id for p in profiles):
                return denied()
    elif user is not None:
        return denied()
    try:
        config = start_social_auth(
            provider_id=provider_id,
            browser_session_id=browser,
            next_target=_login_target(next),
            mode=mode,
            link_user_id=actor_id,
            link_nonce=nonce,
            resume_provider_id=resume,
            widget=True,
            widget_challenge=challenge or None,
        )
    except SocialAuthError:
        return denied("unavailable", 409)
    return JSONResponse(config, headers=_OAUTH_HEADERS)


@router.post("/auth/oauth/google/credential")
async def google_widget_credential(request: Request):
    from urllib.parse import parse_qsl

    from app.services.auth.google_identity import exchange_google_widget
    from app.services.auth.social_login import SocialAuthError

    fallback = _ACCOUNT_SECURITY if getattr(request.state, "web_user", None) is not None else "/web/login"
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
        return _oauth_error(request, "Некорректный запрос входа.", fallback)
    # Allow the 16 KiB ID token plus form fields. The URL-encoded parser
    # must never buffer an unbounded body, even without a trusted length.
    limit = 20 * 1024
    lengths = request.headers.getlist("content-length")
    if lengths:
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,20}", lengths[0]):
            return Response(status_code=400, headers=_OAUTH_HEADERS)
        if int(lengths[0]) > limit:
            return Response(status_code=413, headers=_OAUTH_HEADERS)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            return Response(status_code=413, headers=_OAUTH_HEADERS)
        body.extend(chunk)
    try:
        pairs = parse_qsl(
            body.decode("ascii"), keep_blank_values=True, strict_parsing=True, max_num_fields=3, errors="strict"
        )
        form = dict(pairs)
        if set(form) != {"_csrf", "state", "credential"}:
            raise ValueError
    except ValueError:
        return _oauth_error(request, "Некорректный запрос входа.", fallback)
    browser_id = request.session.get(_AUTH_BROWSER_KEY)
    if not browser_id or not verify_request_token(request, form["_csrf"]):
        return _oauth_error(request, "Сессия истекла, попробуйте ещё раз.", fallback)
    if not _owner(getattr(request.state, "web_user", None)):
        return Response(status_code=403, headers=_OAUTH_HEADERS)
    try:
        identity, pending = await exchange_google_widget(
            browser_session_id=browser_id, state=form["state"], credential=form["credential"]
        )
    except SocialAuthError:
        return _oauth_error(request, "Не удалось подтвердить вход через Google.", fallback)
    return await _finish_social_auth(request, identity, pending)


@router.get("/auth/oauth/yandex/complete")
async def yandex_widget_complete(request: Request):
    from .deps import templates

    completion = request.session.pop("_widget_completion", None)
    if not completion or not 0 <= time.time() - completion[2] < 120:
        return RedirectResponse(_APP_HOME, status_code=303, headers=_OAUTH_HEADERS)
    state, target, _ = completion
    if not target.startswith("/") or target.startswith("//") or "\\" in target:
        target = _APP_HOME
    return templates.TemplateResponse(
        request=request,
        name="web/social_widget_complete.html",
        context={"state": state, "target": target},
        headers={
            **_OAUTH_HEADERS,
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; base-uri 'none'; frame-ancestors 'none'",
        },
    )


@router.get("/auth/oauth/yandex/continue")
async def yandex_widget_continue(request: Request):
    from app.services.auth.social_login import SocialAuthError, social_auth_state_store

    try:
        pending = social_auth_state_store.consume(
            request.session.pop("_widget_continue", None),
            provider_id="google",
            browser_session_id=request.session.get(_AUTH_BROWSER_KEY),
        )
    except SocialAuthError:
        return RedirectResponse(_ACCOUNT_SECURITY, status_code=303, headers=_OAUTH_HEADERS)
    if (
        pending.mode != "resume"
        or recent_auth_nonce(request) != pending.link_nonce
        or pending.link_user_id != request.state.web_user.id
    ):
        return _oauth_error(request, "Подтверждение истекло. Начните подключение заново.", _ACCOUNT_SECURITY)
    return _begin_social_auth(request, pending.provider_id, "link")


@router.get("/auth/oauth/{provider_id}/callback")
async def social_oauth_callback(
    request: Request,
    provider_id: str,
    state: str = "",
    code: str = "",
    error: str = "",
):
    from app.services.auth.social_login import SocialAuthError, exchange_social_identity, social_auth_state_store

    user = getattr(request.state, "web_user", None)
    fallback = _ACCOUNT_SECURITY if user is not None else "/web/login"
    browser_id = request.session.get(_AUTH_BROWSER_KEY)
    if not isinstance(browser_id, str) or not browser_id:
        return _oauth_error(request, "Сеанс входа истёк. Попробуйте ещё раз.", fallback)
    if any(len(request.query_params.getlist(k)) > 1 for k in ("state", "code", "error")) or bool(code) == bool(error):
        return _oauth_error(request, "Некорректный ответ провайдера авторизации.", fallback)

    channel = social_auth_state_store.lookup(state, browser_id)
    if provider_id == "google" and not _owner(user):
        if (
            user is not None
            or not channel
            or channel.mode != "owner"
            or channel.link_user_id != request.session.get(_OWNER_HINT)
        ):
            return Response(status_code=403, headers=_OAUTH_HEADERS)
    try:
        identity, pending = await exchange_social_identity(
            provider_id=provider_id,
            browser_session_id=browser_id,
            state=state,
            code=code,
            cancelled=error == "access_denied" and not code,
        )
    except SocialAuthError as exc:
        if exc.code == "cancelled":
            add_flash(request, "info", "Вход через сторонний сервис отменён.")
            response = RedirectResponse(fallback, status_code=303, headers=_OAUTH_HEADERS)
        else:
            response = _oauth_error(request, "Не удалось подтвердить вход через внешний аккаунт.", fallback)
    else:
        response = await _finish_social_auth(request, identity, pending)

    if channel and channel.widget and provider_id == channel.provider_id == "yandex" and "location" in response.headers:
        # Change only Location to preserve workspace cookies and flashes.
        request.session["_widget_completion"] = [channel.state_token, response.headers["location"], int(time.time())]
        response.headers["location"] = "/web/auth/oauth/yandex/complete"
    return response


async def _finish_social_auth(request, identity, pending):
    from sqlalchemy import func, select
    from sqlalchemy.exc import IntegrityError

    from app.core.database import async_session_maker
    from app.models import SocialAuthBinding
    from app.models.managers.tenant_manager import PlanLimitError
    from app.services.auth.social_login import SocialAuthError, social_auth_state_store
    from app.services.auth.yandex_profile import fill_social_profile

    provider_id = identity.provider_id
    user = getattr(request.state, "web_user", None)
    fallback = _ACCOUNT_SECURITY if user is not None else "/web/login"
    google = "google" in (provider_id, pending.resume_provider_id)
    if google:
        if pending.mode == "owner":
            if user is not None or pending.widget or pending.link_user_id != request.session.get(_OWNER_HINT):
                return Response(status_code=403, headers=_OAUTH_HEADERS)
        elif pending.mode not in {"link", "reauth"} or not _owner(user):
            return Response(status_code=403, headers=_OAUTH_HEADERS)
    role_allowed = User.role.has(codename="superuser") if google else True
    bound = select(SocialAuthBinding).where(
        SocialAuthBinding.provider_id == identity.provider_id,
        SocialAuthBinding.provider_subject == identity.subject,
    )
    if pending.mode == "reauth":
        # An existing binding, never an email or the target provider, proves
        # this is still the actor that requested the additional login method.
        if not getattr(user, "is_active", False) or user.id != pending.link_user_id:
            return _oauth_error(request, "Аккаунт изменился. Начните подключение заново.", fallback)
        async with async_session_maker() as session:
            existing = await session.scalar(
                bound.join(User, User.id == SocialAuthBinding.user_id).where(
                    User.id == user.id, User.is_active.is_(True), role_allowed
                )
            )
        if existing is None:
            return _oauth_error(request, "Этот профиль не подключён к текущему аккаунту.", fallback)
        if pending.widget:
            # Keep the password form usable until proof by a bound provider.
            # A concurrent submit must win exactly once across all methods.
            try:
                challenge = social_auth_state_store.consume(
                    pending.widget_challenge,
                    provider_id=pending.resume_provider_id,
                    browser_session_id=pending.browser_session_id,
                )
            except SocialAuthError:
                return _oauth_error(request, "Подтверждение истекло. Начните подключение заново.", fallback)
            if challenge.mode != "challenge" or challenge.link_user_id != user.id:
                return _oauth_error(request, "Аккаунт изменился. Начните подключение заново.", fallback)
            if provider_id == "yandex":
                # Resume in the original tab. No provider URL or fresh OAuth state
                # crosses the popup messaging boundary.
                _remember_recent_auth(request, user.id)
                resume = social_auth_state_store.issue(
                    provider_id=pending.resume_provider_id,
                    browser_session_id=_auth_browser(request),
                    mode="resume",
                    link_user_id=user.id,
                    link_nonce=recent_auth_nonce(request),
                    redirect_uri="",
                )
                request.session["_widget_continue"] = resume.state_token
                return RedirectResponse("/web/auth/oauth/yandex/continue", status_code=303, headers=_OAUTH_HEADERS)
        return _resume_link(request, pending.resume_provider_id)

    if pending.mode == "link":
        if (
            user is None
            or not pending.link_nonce
            or recent_auth_nonce(request) != pending.link_nonce
            or user.id != pending.link_user_id
        ):
            return _oauth_error(request, "Подтверждение истекло. Начните подключение заново.", fallback)
        try:
            async with async_session_maker() as session, session.begin():
                current = await session.scalar(select(User).where(User.id == user.id, role_allowed).with_for_update())
                if not current or not current.is_active:
                    return _oauth_error(request, "Не удалось подтвердить подключение.", fallback)
                existing = await session.scalar(bound)
                if existing is not None and existing.user_id != current.id:
                    return _oauth_error(request, "Не удалось подключить этот профиль.", fallback)
                if existing is None:
                    # Both the external subject and each user's provider slot are unique.
                    session.add(
                        SocialAuthBinding(
                            user_id=current.id, provider_id=identity.provider_id, provider_subject=identity.subject
                        )
                    )
                    await session.flush()
        except IntegrityError:
            return _oauth_error(request, "Не удалось подключить этот профиль.", fallback)
        if not await fill_social_profile(current, identity):
            return _oauth_error(request, "Не удалось подтвердить подключение.", fallback)
        add_flash(request, "success", "Внешний профиль подключён для входа в аккаунт.")
        return RedirectResponse(_ACCOUNT_SECURITY, status_code=303, headers=_OAUTH_HEADERS)

    if user is not None:
        return _oauth_error(request, "Сеанс изменился. Начните вход заново.", fallback)
    if pending.mode in {"login", "owner"}:
        async with async_session_maker() as session:
            existing_user = await session.scalar(
                select(User)
                .join(SocialAuthBinding, SocialAuthBinding.user_id == User.id)
                .where(
                    SocialAuthBinding.provider_id == identity.provider_id,
                    SocialAuthBinding.provider_subject == identity.subject,
                    User.is_active.is_(True),
                    role_allowed,
                    User.id == pending.link_user_id if google else True,
                )
            )
        if existing_user is None or not existing_user.is_active:
            if provider_id == "yandex":
                return _yandex_link_hint(request)
            return _oauth_error(
                request,
                "Войдите привычным способом и проверьте подключение профиля в настройках.",
                fallback,
            )
        if not await fill_social_profile(existing_user, identity):
            return _oauth_error(request, "Не удалось подтвердить вход в аккаунт.", fallback)
        request.session["token"] = create_tokens_pair(subject=str(existing_user.id))["access_token"]
        _remember_recent_auth(request, existing_user.id)
        for key in ("app_tenant_id", "_flashes", "evidence_context"):
            request.session.pop(key, None)
        return RedirectResponse(pending.next_target or _APP_HOME, status_code=303, headers=_OAUTH_HEADERS)

    if pending.mode != "register" or not identity.email:
        return _oauth_error(request, "Не удалось подтвердить регистрацию.", "/web/register")
    viewer = await Role.objects.get(codename=PlatformRoleType.USER.value)
    if viewer is None:
        return _oauth_error(request, "Не настроены роли — обратитесь к оператору.", "/web/register")

    username = await _unique_username(identity.preferred_username)
    try:
        async with async_session_maker() as session, session.begin():
            # Existing addresses are a conflict only; never an authentication factor.
            if (
                await session.scalar(bound) is not None
                or await session.scalar(select(User.id).where(func.lower(User.email) == func.lower(identity.email)))
                is not None
            ):
                if provider_id == "yandex":
                    return _yandex_link_hint(request)
                return _oauth_error(
                    request,
                    "Не удалось зарегистрироваться. Войдите привычным способом и подключите профиль.",
                    "/web/login",
                )
            user = await User.objects.create_user(
                username=username,
                email=identity.email,
                password=secrets.token_urlsafe(32),
                role_id=viewer.id,
                session=session,
            )
            session.add(
                SocialAuthBinding(user_id=user.id, provider_id=identity.provider_id, provider_subject=identity.subject)
            )
            await session.flush()
            # Do not publish a personal Yandex name as the workspace title.
            title = username if provider_id == "yandex" else identity.display_name or username
            tenant_id = await _create_workspace(user, title, session=session)
    except (PlanLimitError, IntegrityError):
        return _oauth_error(
            request,
            "Не удалось завершить регистрацию. Попробуйте снова или войдите привычным способом.",
            "/web/register",
        )

    if not await fill_social_profile(user, identity):
        return _oauth_error(request, "Не удалось подтвердить вход в аккаунт.", fallback)
    request.session["token"] = create_tokens_pair(subject=str(user.id))["access_token"]
    _remember_recent_auth(request, user.id)
    for key in ("app_tenant_id", "_flashes", "evidence_context"):
        request.session.pop(key, None)
    add_flash(request, "success", "Аккаунт и workspace созданы. Добро пожаловать!")
    return remember_workspace(
        request,
        RedirectResponse(pending.next_target or _APP_HOME, status_code=303, headers=_OAUTH_HEADERS),
        user.id,
        tenant_id,
    )
