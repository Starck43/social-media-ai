"""Auth & onboarding pages: /login, /register, /invite, /logout.

Sessions: the access JWT lives in the server-side session cookie (the same
pattern sqladmin/dashboard use), never in a first-party JS variable. The UI
token is *not* a tenant claim — `TenantUIMiddleware` resolves workspaces from
`tenant_users` web memberships.
"""

from __future__ import annotations

import re
import secrets

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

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


def _social_auth_flags() -> dict[str, bool]:
    from app.services.auth.social_login import google_auth_configured, yandex_auth_configured

    return {
        "google_auth_configured": google_auth_configured(),
        "yandex_auth_configured": yandex_auth_configured(),
    }


@router.get("/login")
async def login_page(request: Request):
    target = _login_target(request.query_params.get("next"))
    if getattr(request.state, "web_user", None) is not None:
        return RedirectResponse(target or _APP_HOME, status_code=302, headers=_NO_STORE)
    return render(request, "web/login.html", next=target, **_social_auth_flags())


@router.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form(""),
    token: str = Form("", alias="_csrf"),
):
    if not ensure_csrf(request, token):
        return render(
            request,
            "web/login.html",
            next=_login_target(next),
            status_code=403,
            error="Сессия истекла, попробуйте ещё раз",
            **_social_auth_flags(),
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
            **_social_auth_flags(),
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
            **_social_auth_flags(),
        )
    await clear_login_failures(username)
    tokens = create_tokens_pair(subject=str(user.id))
    request.session["token"] = tokens["access_token"]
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
        request.session.pop("app_tenant_id", None)
        request.session.pop("_flashes", None)
        request.session.pop("evidence_context", None)
    return response


# ------------------------------------------------------------ register ----


@router.get("/register")
async def register_page(request: Request):
    if getattr(request.state, "web_user", None) is not None:
        return RedirectResponse(_APP_HOME, status_code=302, headers=_NO_STORE)
    return render(request, "web/register.html", **_social_auth_flags())


@router.post("/register")
async def register_submit(
    request: Request,
    username: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    workspace: str = Form(""),
    token: str = Form("", alias="_csrf"),
):
    if not ensure_csrf(request, token):
        return render(
            request,
            "web/register.html",
            status_code=403,
            error="Сессия истекла, попробуйте ещё раз",
            **_social_auth_flags(),
        )
    errors = []
    if len(username) < 3 or len(username) > 50:
        errors.append("Имя пользователя — от 3 до 50 символов")
    if len(password) < 8:
        errors.append("Пароль — не короче 8 символов")
    if await User.objects.get_by_username_or_email(username) is not None:
        errors.append("Такое имя пользователя уже занято")
    if await User.objects.exists(email=email):
        errors.append("Такой e-mail уже зарегистрирован")
    if errors:
        return render(
            request,
            "web/register.html",
            status_code=400,
            error="; ".join(errors),
            form={"username": username, "email": email, "workspace": workspace},
            **_social_auth_flags(),
        )

    viewer = await Role.objects.get(codename=PlatformRoleType.USER.value)
    if viewer is None:
        return render(
            request,
            "web/register.html",
            status_code=500,
            error="Не настроены роли — обратитесь к оператору",
            **_social_auth_flags(),
        )
    from app.core.database import async_session_maker
    from app.models.managers.tenant_manager import PlanLimitError

    try:
        async with async_session_maker() as session, session.begin():
            user = await User.objects.create_user(
                username=username, email=email, password=password, role_id=viewer.id, session=session
            )
            tenant_id = await _create_workspace(user, workspace or username, session=session)
    except PlanLimitError as error:
        return render(request, "web/register.html", status_code=409, error=str(error), **_social_auth_flags())
    tokens = create_tokens_pair(subject=str(user.id))
    request.session["token"] = tokens["access_token"]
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

_AUTH_BROWSER_KEY = "_auth_oauth_browser"
_OAUTH_HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}


async def _unique_username(base: str) -> str:
    candidate = base[:50]
    while await User.objects.get_by_username_or_email(candidate) is not None:
        candidate = f"{base[:43]}_{secrets.token_hex(3)}"
    return candidate


@router.post("/auth/oauth/{provider_id}/start")
async def social_oauth_start(
    request: Request,
    provider_id: str,
    next: str = Form(""),
    mode: str = Form("login"),
    token: str = Form("", alias="_csrf"),
):
    from app.services.auth.social_login import SocialAuthError, start_social_auth

    fallback = "/web/register" if mode == "register" else "/web/login"
    if not ensure_csrf(request, token):
        add_flash(request, "error", "Сессия истекла, попробуйте ещё раз.")
        return RedirectResponse(fallback, status_code=303, headers=_OAUTH_HEADERS)
    browser_id = request.session.get(_AUTH_BROWSER_KEY)
    if not isinstance(browser_id, str) or len(browser_id) < 32:
        browser_id = secrets.token_urlsafe(32)
        request.session[_AUTH_BROWSER_KEY] = browser_id
    try:
        authorize_url = start_social_auth(
            provider_id=provider_id,
            browser_session_id=browser_id,
            next_target=_login_target(next),
            mode=mode,
        )
    except SocialAuthError:
        label = "Google" if provider_id == "google" else "Яндекс ID"
        add_flash(request, "error", f"Вход через {label} пока не настроен на сервере.")
        return RedirectResponse(fallback, status_code=303, headers=_OAUTH_HEADERS)
    return RedirectResponse(authorize_url, status_code=303, headers=_OAUTH_HEADERS)


@router.get("/auth/oauth/{provider_id}/callback")
async def social_oauth_callback(
    request: Request,
    provider_id: str,
    state: str = "",
    code: str = "",
    error: str = "",
):
    from sqlalchemy import func, select
    from sqlalchemy.exc import IntegrityError

    from app.core.database import async_session_maker
    from app.models.managers.tenant_manager import PlanLimitError
    from app.services.auth.social_login import SocialAuthError, exchange_social_identity

    browser_id = request.session.get(_AUTH_BROWSER_KEY)
    if not isinstance(browser_id, str) or not browser_id:
        add_flash(request, "error", "Сеанс входа истёк. Попробуйте ещё раз.")
        return RedirectResponse("/web/login", status_code=303, headers=_OAUTH_HEADERS)
    if any(len(request.query_params.getlist(k)) > 1 for k in ("state", "code", "error")) or bool(code) == bool(error):
        add_flash(request, "error", "Некорректный ответ провайдера авторизации.")
        return RedirectResponse("/web/login", status_code=303, headers=_OAUTH_HEADERS)

    cancelled = error == "access_denied" and not code
    try:
        identity, pending = await exchange_social_identity(
            provider_id=provider_id,
            browser_session_id=browser_id,
            state=state,
            code=code,
            cancelled=cancelled,
        )
    except SocialAuthError as exc:
        if exc.code == "cancelled":
            add_flash(request, "info", "Вход через сторонний сервис отменён.")
        elif exc.code == "email_not_verified":
            add_flash(request, "error", "E-mail в аккаунте провайдера не подтверждён.")
        else:
            add_flash(request, "error", "Не удалось подтвердить вход через внешний аккаунт.")
        return RedirectResponse("/web/login", status_code=303, headers=_OAUTH_HEADERS)

    async with async_session_maker() as session:
        existing = await session.scalar(select(User).where(func.lower(User.email) == identity.email))

    if existing is not None:
        if not existing.is_active:
            add_flash(request, "error", "Аккаунт отключён. Обратитесь к администратору.")
            return RedirectResponse("/web/login", status_code=303, headers=_OAUTH_HEADERS)
        tokens = create_tokens_pair(subject=str(existing.id))
        request.session["token"] = tokens["access_token"]
        request.session.pop("app_tenant_id", None)
        request.session.pop("_flashes", None)
        request.session.pop("evidence_context", None)
        request.session.pop(_AUTH_BROWSER_KEY, None)
        return RedirectResponse(pending.next_target or _APP_HOME, status_code=303, headers=_OAUTH_HEADERS)

    viewer = await Role.objects.get(codename=PlatformRoleType.USER.value)
    if viewer is None:
        add_flash(request, "error", "Не настроены роли — обратитесь к оператору.")
        return RedirectResponse("/web/register", status_code=303, headers=_OAUTH_HEADERS)

    username = await _unique_username(identity.preferred_username)
    workspace_name = identity.display_name or username
    try:
        async with async_session_maker() as session, session.begin():
            user = await User.objects.create_user(
                username=username,
                email=identity.email,
                password=secrets.token_urlsafe(32),
                role_id=viewer.id,
                session=session,
            )
            tenant_id = await _create_workspace(user, workspace_name, session=session)
    except PlanLimitError as exc:
        add_flash(request, "error", str(exc))
        return RedirectResponse("/web/register", status_code=303, headers=_OAUTH_HEADERS)
    except IntegrityError:
        add_flash(request, "error", "Аккаунт с этим адресом уже существует. Попробуйте войти ещё раз.")
        return RedirectResponse("/web/login", status_code=303, headers=_OAUTH_HEADERS)

    tokens = create_tokens_pair(subject=str(user.id))
    request.session["token"] = tokens["access_token"]
    request.session.pop("app_tenant_id", None)
    request.session.pop("_flashes", None)
    request.session.pop("evidence_context", None)
    request.session.pop(_AUTH_BROWSER_KEY, None)
    add_flash(request, "success", "Аккаунт и workspace созданы. Добро пожаловать!")
    return remember_workspace(
        request, RedirectResponse(pending.next_target or _APP_HOME, status_code=303, headers=_OAUTH_HEADERS), user.id, tenant_id
    )
