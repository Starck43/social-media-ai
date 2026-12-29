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


@router.get("/login")
async def login_page(request: Request):
    target = _login_target(request.query_params.get("next"))
    if getattr(request.state, "web_user", None) is not None:
        return RedirectResponse(target or _APP_HOME, status_code=302, headers=_NO_STORE)
    return render(request, "web/login.html", next=target)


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
        )
    # The budget is shared with the console and the API and stored in the
    # database: a new cookie does not hand the visitor another attempt.
    address = client_address(request)
    try:
        await guard_login(username, address)
    except LoginLocked:
        return render(
            request, "web/login.html", next=_login_target(next), status_code=400, error="Неверный логин или пароль"
        )
    try:
        user = await authenticate(username, password, verify_password)
    except Exception:
        # `authenticate` answers 400 for wrong credentials, inactive users and the
        # same generic message for both; the page only needs one generic message too.
        await record_login_failure(username, address)
        return render(
            request, "web/login.html", next=_login_target(next), status_code=400, error="Неверный логин или пароль"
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
    return render(request, "web/register.html")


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
        return render(request, "web/register.html", status_code=403, error="Сессия истекла, попробуйте ещё раз")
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
        )

    viewer = await Role.objects.get(codename=PlatformRoleType.USER.value)
    if viewer is None:
        return render(request, "web/register.html", status_code=500, error="Не настроены роли — обратитесь к оператору")
    from app.core.database import async_session_maker
    from app.models.managers.tenant_manager import PlanLimitError

    try:
        async with async_session_maker() as session, session.begin():
            user = await User.objects.create_user(
                username=username, email=email, password=password, role_id=viewer.id, session=session
            )
            tenant_id = await _create_workspace(user, workspace or username, session=session)
    except PlanLimitError as error:
        return render(request, "web/register.html", status_code=409, error=str(error))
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
