"""Settings-only Gmail authorization and transient, read-only mailbox preview."""

from __future__ import annotations

import secrets
from urllib.parse import parse_qsl

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.admin.csrf import verify_request_token
from app.core.permissions import set_current_user
from app.core.tenant_context import tenant_scope
from app.integrations.email.gmail_connection import GmailConnectionError, gmail_configured, gmail_connection

from .deps import add_flash, perms_can, render

router = APIRouter(prefix="/gmail")
GMAIL_BACK = "/web/settings?tab=connections#conn-ws-gmail"
_BROWSER_KEY = "_gmail_oauth_browser"
_SCOPE_FIELDS = frozenset({"_csrf", "tenant_id", "actor_id"})
_MAX_FORM_BYTES = 1024


def _private(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _return():
    return _private(RedirectResponse(GMAIL_BACK, status_code=303))


def _denied():
    return _private(HTMLResponse("Подключение Gmail недоступно для этого аккаунта или пространства.", status_code=403))


def _scope(request: Request) -> tuple[int, int]:
    from .settings import _workspace_access

    tenant_id = getattr(request.state, "tenant_id", None)
    if not _workspace_access(request, tenant_id) or not perms_can(request, "source", "create"):
        raise PermissionError
    user = request.state.web_user
    if request.headers.get("X-App-Workspace", str(tenant_id)) != str(tenant_id) or request.headers.get(
        "X-App-User", str(user.id)
    ) != str(user.id):
        raise PermissionError
    set_current_user(user)
    return tenant_id, user.id


async def _validate_action(request: Request) -> tuple[int, int]:
    tenant_id, actor_id = _scope(request)
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/x-www-form-urlencoded":
        raise ValueError
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > _MAX_FORM_BYTES:
            raise ValueError
        content.extend(chunk)
    pairs = parse_qsl(
        content.decode("utf-8"), keep_blank_values=True, strict_parsing=True, max_num_fields=len(_SCOPE_FIELDS)
    )
    form = dict(pairs)
    if (
        len(pairs) != len(_SCOPE_FIELDS)
        or set(form) != _SCOPE_FIELDS
        or form["tenant_id"] != str(tenant_id)
        or form["actor_id"] != str(actor_id)
        or not verify_request_token(request, form["_csrf"])
    ):
        raise PermissionError
    return tenant_id, actor_id


@router.post("/start")
async def start(request: Request):
    try:
        tenant_id, actor_id = await _validate_action(request)
    except (ValueError, PermissionError):
        return _denied()
    if not gmail_configured():
        add_flash(request, "error", "Вход через Google для Gmail пока не настроен.")
        return _return()
    browser_session_id = request.session.get(_BROWSER_KEY)
    if not isinstance(browser_session_id, str) or len(browser_session_id) != 43:
        browser_session_id = secrets.token_urlsafe(32)
        request.session[_BROWSER_KEY] = browser_session_id
    try:
        with tenant_scope(tenant_id):
            target = await gmail_connection.start(
                tenant_id=tenant_id, actor_id=actor_id, browser_session_id=browser_session_id
            )
    except GmailConnectionError:
        add_flash(request, "error", "Не удалось начать вход через Google. Проверьте доступ или попробуйте ещё раз.")
        return _return()
    return _private(RedirectResponse(target, status_code=303))


_GMAIL_ERRORS = {
    "gmail_api_disabled": "Gmail API выключен. Включите его в проекте Google Cloud и повторите подключение через несколько минут.",
    "gmail_access_denied": "Google не разрешил доступ к Gmail. Проверьте разрешения и ограничения аккаунта.",
    "oauth_scope_mismatch": "Google не подтвердил доступ только к заголовкам писем. Проверьте разрешения Gmail.",
    "oauth_account_mismatch": "Выберите тот же ящик Google. Чтобы сменить ящик, сначала отключите текущий.",
    "oauth_state_invalid": "Сеанс подключения Gmail истёк. Начните подключение заново.",
    "gmail_rate_limited": "Google временно ограничил запросы. Повторите подключение позже.",
    "connection_denied": "Недостаточно прав для подключения Gmail в этом пространстве.",
    "google_unavailable": "Нет связи с Google. Попробуйте позже.",
    "gmail_unavailable": "Gmail временно недоступен. Попробуйте позже.",
    "oauth_exchange_failed": "Google не выдал доступ к Gmail. Проверьте настройки OAuth и повторите вход.",
}


@router.get("/callback")
async def callback(request: Request, state: str = "", code: str = "", error: str = ""):
    try:
        tenant_id, actor_id = _scope(request)
        browser_session_id = request.session.get(_BROWSER_KEY)
        if not isinstance(browser_session_id, str) or not browser_session_id or not gmail_configured():
            raise PermissionError
        if not state or len(state) > 2048 or len(code) > 4096 or len(error) > 256 or bool(code) == bool(error):
            raise ValueError
        if any(len(request.query_params.getlist(key)) > 1 for key in ("state", "code", "error")):
            raise ValueError
        cancelled = error == "access_denied" and not code
        with tenant_scope(tenant_id):
            account = await gmail_connection.callback(
                tenant_id=tenant_id,
                actor_id=actor_id,
                browser_session_id=browser_session_id,
                state=state,
                code=code,
                cancelled=cancelled,
            )
        if cancelled and account is None:
            add_flash(request, "info", "Вход через Google отменён.")
        elif account and not error:
            add_flash(request, "success", "Gmail подключён через Google.")
        else:
            raise ValueError
    except GmailConnectionError as exc:
        add_flash(request, "error", _GMAIL_ERRORS.get(exc.code, "Не удалось проверить ящик Gmail. Повторите вход."))
    except (PermissionError, ValueError):
        add_flash(request, "error", "Не удалось подтвердить сеанс Gmail. Начните подключение заново.")
    return _return()


@router.post("/preview")
async def preview(request: Request):
    try:
        tenant_id, actor_id = await _validate_action(request)
        if (
            request.headers.get("X-Source-Connect") != "gmail"
            or request.headers.get("X-Connector-Surface") != "settings"
        ):
            raise PermissionError
    except (ValueError, PermissionError):
        return _denied()
    if not gmail_configured():
        add_flash(request, "error", "Вход через Google для Gmail пока не настроен.")
        return _return()
    try:
        with tenant_scope(tenant_id):
            messages = await gmail_connection.preview(tenant_id=tenant_id, actor_id=actor_id)
    except GmailConnectionError as exc:
        add_flash(
            request,
            "error",
            _GMAIL_ERRORS.get(exc.code, "Не удалось прочитать список писем. Проверьте подключение Gmail."),
        )
        return _return()
    return _private(render(request, "web/_gmail_preview.html", messages=messages))


@router.post("/disconnect")
async def disconnect(request: Request):
    try:
        tenant_id, actor_id = await _validate_action(request)
    except (ValueError, PermissionError):
        return _denied()
    try:
        with tenant_scope(tenant_id):
            await gmail_connection.disconnect(tenant_id=tenant_id, actor_id=actor_id)
    except GmailConnectionError:
        add_flash(request, "error", "Не удалось отключить Gmail.")
        return _return()
    add_flash(request, "success", "Gmail отключён в этом пространстве.")
    return _return()
