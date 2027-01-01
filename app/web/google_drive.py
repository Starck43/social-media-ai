"""Settings-only Google Drive folder picker and OAuth callback."""

from __future__ import annotations

from urllib.parse import parse_qsl

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app.admin.csrf import SESSION_ID_KEY, verify_request_token
from app.core.permissions import set_current_user
from app.core.tenant_context import tenant_scope
from app.integrations.file_workspace.plain_text import MAX_CREATE_BYTES
from app.integrations.google_drive.api import DriveError
from app.integrations.google_drive.connection import google_drive_connection

from .deps import add_flash, perms_can

router = APIRouter(prefix="/settings/oauth/google_drive")
_BACK = "/web/settings?tab=connections#conn-ws-google_drive"
_SCOPE_FIELDS = {"_csrf", "tenant_id", "actor_id"}
_MAX_FORM_BYTES = 8192
_PRIVATE = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}
_ERRORS = {
    "oauth_stale_grant": "Подключение изменилось. Проверьте папки и повторите действие.",
    "oauth_unconfigured": "Вход через Google Drive пока не настроен.",
    "oauth_reauth_required": "Переподключите Google Drive.",
    "oauth_account_mismatch": "Выберите прежний аккаунт Google. Для смены аккаунта отключите текущий.",
    "oauth_scope_mismatch": "Подтвердите запрошенные разрешения Google Drive.",
    "oauth_scope_required": "Подключите Google Drive с разрешением для выбранного режима.",
    "drive_access_denied": "Проверьте разрешения для выбранной папки в приложении и в Google Drive.",
    "drive_invalid_folder": "Эта папка недоступна в вашем Google Drive.",
    "drive_invalid_page": "Список устарел. Откройте папку заново.",
    "drive_too_many_folders": "Достигнут предел выбранных папок.",
    "drive_invalid_access": "Выберите разрешённый режим доступа к папке.",
    "drive_invalid_file": "Текстовый файл недоступен в выбранной папке.",
    "drive_invalid_text": "Проверьте имя файла, формат и размер текста.",
    "drive_name_conflict": "Файл с таким именем уже существует в этой папке.",
    "drive_confirmation_required": "Подтверждение истекло. Вернитесь к списку и проверьте папку перед новой попыткой.",
    "drive_create_unknown": "Не удалось подтвердить создание файла. Обновите список перед новой попыткой.",
    "connection_denied": "Подключение недоступно для этого аккаунта или пространства.",
}


def _error(code: str, status_code: int = 400):
    return JSONResponse(
        {"error": {"code": code, "message": _ERRORS.get(code, "Не удалось выполнить действие с Google Drive.")}},
        status_code=status_code,
        headers=_PRIVATE,
    )


def _back():
    return RedirectResponse(_BACK, status_code=303, headers=_PRIVATE)


def _scope(request: Request, *, removal: bool = False) -> tuple[int, int]:
    from .settings import _workspace_access

    tenant_id = getattr(request.state, "tenant_id", None)
    if (
        not _workspace_access(request, tenant_id)
        or not perms_can(request, "source", "create")
        or (not removal and not perms_can(request, "source", "view"))
    ):
        raise PermissionError
    user = request.state.web_user
    if request.headers.get("X-App-Workspace", str(tenant_id)) != str(tenant_id) or request.headers.get(
        "X-App-User", str(user.id)
    ) != str(user.id):
        raise PermissionError
    set_current_user(user)
    return tenant_id, user.id


def _browser_session(request: Request) -> str:
    browser_session_id = request.session.get(SESSION_ID_KEY)
    if not isinstance(browser_session_id, str) or not browser_session_id:
        raise PermissionError
    return browser_session_id


async def _action(
    request: Request,
    *,
    fields: tuple[str, ...] = (),
    optional: tuple[str, ...] = (),
    removal: bool = False,
    max_bytes: int = _MAX_FORM_BYTES,
) -> tuple[int, int, dict[str, str]]:
    tenant_id, actor_id = _scope(request, removal=removal)
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/x-www-form-urlencoded":
        raise ValueError
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > max_bytes:
            raise ValueError
        content.extend(chunk)
    required = _SCOPE_FIELDS.union(fields)
    allowed = required.union(optional)
    pairs = parse_qsl(
        content.decode("utf-8"),
        keep_blank_values=True,
        strict_parsing=True,
        errors="strict",
        max_num_fields=len(allowed),
    )
    form = dict(pairs)
    if (
        len(pairs) != len(form)
        or not required <= form.keys() <= allowed
        or form["tenant_id"] != str(tenant_id)
        or form["actor_id"] != str(actor_id)
        or not verify_request_token(request, form["_csrf"])
    ):
        raise PermissionError
    return tenant_id, actor_id, {key: value for key, value in form.items() if key not in _SCOPE_FIELDS}


@router.post("/start")
async def start(request: Request):
    try:
        escalation_fields = ("revision", "folder_id", "access")
        tenant_id, actor_id, data = await _action(request, optional=escalation_fields)
        if data and (data.keys() != set(escalation_fields) or not all(data.values())):
            raise ValueError
        with tenant_scope(tenant_id):
            target = await google_drive_connection.start(
                tenant_id=tenant_id, actor_id=actor_id, browser_session_id=_browser_session(request), **data
            )
    except (PermissionError, ValueError):
        return _error("connection_denied", 403)
    except DriveError as exc:
        if exc.code in {"connection_denied", "oauth_unconfigured"}:
            return _error(exc.code, 403)
        add_flash(request, "error", _ERRORS.get(exc.code, "Не удалось начать подключение Google Drive."))
        return _back()
    return RedirectResponse(target, status_code=303, headers=_PRIVATE)


@router.get("/callback")
async def callback(request: Request, state: str = "", code: str = "", error: str = ""):
    try:
        tenant_id, actor_id = _scope(request)
        browser_session_id = _browser_session(request)
        if not state or len(state) > 128 or len(code) > 4096 or len(error) > 256 or bool(code) == bool(error):
            raise ValueError
        if any(len(request.query_params.getlist(key)) > 1 for key in ("state", "code", "error")):
            raise ValueError
        with tenant_scope(tenant_id):
            await google_drive_connection.callback(
                tenant_id=tenant_id,
                actor_id=actor_id,
                browser_session_id=browser_session_id,
                state=state,
                code=code,
                cancelled=bool(error),
            )
    except (PermissionError, ValueError):
        add_flash(request, "error", "Сеанс подключения Google Drive истёк. Начните подключение заново.")
    except DriveError as exc:
        add_flash(request, "error", _ERRORS.get(exc.code, "Не удалось подключить Google Drive."))
    else:
        if error == "access_denied":
            add_flash(request, "info", "Вход через Google Drive отменён.")
        elif error:
            add_flash(request, "error", "Google не завершил подключение Google Drive.")
        else:
            add_flash(request, "success", "Google Drive подключён. Выберите папки.")
    return _back()


async def _folder_action(request: Request, operation, *, fields=(), optional=(), removal=False, create=False):
    try:
        tenant_id, actor_id, data = await _action(
            request,
            fields=("revision", *fields),
            optional=optional,
            removal=removal,
            max_bytes=_MAX_FORM_BYTES + 3 * MAX_CREATE_BYTES if create else _MAX_FORM_BYTES,
        )
        if create:
            data["browser_session_id"] = _browser_session(request)
        with tenant_scope(tenant_id):
            result = await operation(tenant_id=tenant_id, actor_id=actor_id, **data)
    except (PermissionError, ValueError):
        return _error("connection_denied", 403)
    except DriveError as exc:
        forbidden = {"connection_denied", "oauth_unconfigured", "drive_access_denied"}
        return _error(exc.code, 403 if exc.code in forbidden else 400)
    return JSONResponse(result, headers=_PRIVATE)


@router.post("/browse")
async def browse(request: Request):
    return await _folder_action(request, google_drive_connection.browse, optional=("parent_id", "page_token"))


@router.post("/select")
async def select(request: Request):
    return await _folder_action(request, google_drive_connection.select, fields=("folder_id",))


@router.post("/access")
async def access(request: Request):
    return await _folder_action(request, google_drive_connection.access, fields=("folder_id", "access"))


@router.post("/files")
async def files(request: Request):
    return await _folder_action(request, google_drive_connection.files, fields=("folder_id",), optional=("page_token",))


@router.post("/read")
async def read(request: Request):
    return await _folder_action(request, google_drive_connection.read, fields=("folder_id", "file_id"))


@router.post("/prepare-create")
async def prepare_create(request: Request):
    return await _folder_action(
        request, google_drive_connection.prepare_create, fields=("folder_id", "name", "text"), create=True
    )


@router.post("/create")
async def create(request: Request):
    return await _folder_action(
        request, google_drive_connection.create, fields=("folder_id", "name", "text", "confirmation"), create=True
    )


@router.post("/remove")
async def remove(request: Request):
    return await _folder_action(request, google_drive_connection.remove, fields=("folder_id",), removal=True)


@router.post("/disconnect")
async def disconnect(request: Request):
    return await _folder_action(request, google_drive_connection.disconnect, removal=True)
