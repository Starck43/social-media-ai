"""Default-off folder restriction editor on the existing personal file workspace."""

import hashlib
import hmac
import json
import re
import secrets

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.services.file_workspace.action_forms import action_form, action_token
from app.services.file_workspace.folder_permissions import (
    FolderPolicyConflict,
    FolderPolicyInputError,
    get_folder_permissions,
    set_folder_permissions,
)
from app.services.file_workspace.folder_scopes import (
    SETTINGS_CALLER,
    edit_folder_choice,
    list_folder_choices,
    return_folder_choices,
    settings_folder_scope,
)
from app.web.file_catalog import _actor, _render_catalog

router = APIRouter(prefix="/knowledge/folders")


def _args(request, connection_id):
    args = _actor(request)
    return {**args, "connection_id": connection_id}


def _token(request, args, *, revision):
    key = "folder-policy:" + settings.SECRET_KEY
    base = action_token(request.session, key, **args, object_id=1)
    return hmac.new(
        key.encode(), ("folder-policy-form-v2:" + base + ":" + revision).encode(), hashlib.sha256
    ).hexdigest()


def _error(code):
    return HTTPException(
        code, "Настройки доступа недоступны. Откройте форму заново.", headers={"Cache-Control": "no-store"}
    )


@router.get("/{connection_id}/permissions")
async def folder_permissions_page(
    request: Request, connection_id: int, path: str | None = Query(None, max_length=1024)
):
    args = _args(request, connection_id)
    if not 1 <= connection_id <= 2147483647:
        raise _error(404)
    try:
        view = await get_folder_permissions(**args, path=path)
    except ConnectionDenied:
        raise _error(404) from None
    except FolderPolicyInputError:
        raise _error(400) from None
    except DBAPIError:
        raise _error(503) from None
    return _render_catalog(
        request,
        "web/folder_permissions.html",
        policy=view,
        policy_csrf=_token(request, args, revision=view["revision"]),
    )


@router.post("/{connection_id}/permissions")
async def folder_permissions_save(request: Request, connection_id: int):
    args = _args(request, connection_id)
    if not 1 <= connection_id <= 2147483647 or request.query_params:
        raise _error(400)
    try:
        # Path and action are editable inputs, validated by the owner-bound
        # service. Bind CSRF to the rendered policy revision, not those inputs.
        form = await action_form(
            request,
            {"_csrf", "path", "access", "revision"},
            lambda fields: _token(request, args, revision=fields["revision"]),
        )
    except (ValueError, UnicodeError):
        raise _error(403) from None
    try:
        await set_folder_permissions(
            **args, path=form["path"], access=form["access"], expected_revision=form["revision"]
        )
    except ConnectionDenied:
        raise _error(404) from None
    except FolderPolicyConflict:
        raise _error(409) from None
    except FolderPolicyInputError:
        raise _error(400) from None
    except DBAPIError:
        raise _error(503) from None
    return RedirectResponse(
        f"/knowledge/folders/{connection_id}/permissions", status_code=303, headers={"Cache-Control": "no-store"}
    )


def _selection_args(request, connection_id):
    from app.integrations.catalog.task_capabilities import connector_product_capabilities
    from app.services.tenancy.entitlements import decide

    args = _args(request, connection_id)
    tenant = getattr(request.state, "tenant", None)
    if (
        tenant is None
        or tenant.id != args["tenant_id"]
        or not decide(tenant, connector_product_capabilities("yandex_disk")).allowed
    ):
        raise _error(404)
    return args


def _selection_token(request, args, scope):
    if re.fullmatch(r"[0-9a-f]{32}", scope) is None:
        raise ValueError
    key = "settings-folder-selection:" + settings.SECRET_KEY
    base = action_token(request.session, key, **args, object_id=1)
    return hmac.new(key.encode(), (base + ":" + scope).encode(), hashlib.sha256).hexdigest()


def _selection_response(data):
    return JSONResponse(data, headers={"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"})


@router.get("/{connection_id}/selections")
async def folder_selection_open(request: Request, connection_id: int):
    args = _selection_args(request, connection_id)
    if not 1 <= connection_id <= 2147483647 or request.query_params:
        raise _error(404)
    scope = secrets.token_hex(16)
    csrf = _selection_token(request, args, scope)
    try:
        view = await settings_folder_scope(**args, browser=csrf)
    except ConnectionDenied:
        raise _error(404) from None
    except DBAPIError:
        raise _error(503) from None
    return _selection_response({**view, "scope": scope, "csrf": csrf})


@router.post("/{connection_id}/selections")
async def folder_selection_action(request: Request, connection_id: int):
    args = _selection_args(request, connection_id)
    if not 1 <= connection_id <= 2147483647 or request.query_params:
        raise _error(400)
    try:
        form = await action_form(
            request,
            {"_csrf", "scope", "action", "choice", "choices", "offset", "access"},
            lambda fields: _selection_token(request, args, fields["scope"]),
        )
    except (ValueError, UnicodeError):
        raise _error(403) from None

    action, token, offset, access = (form[key] for key in ("action", "choice", "offset", "access"))
    if action not in {"list", "return", "revoke", "restore"} or access not in {"list", "read"}:
        raise _error(400)
    if not offset.isascii() or not offset.isdecimal() or len(offset) > 7 or int(offset) > 1_000_000:
        raise _error(400)
    try:
        tokens = json.loads(form["choices"])
    except (ValueError, RecursionError):
        raise _error(400) from None
    if (
        not isinstance(tokens, list)
        or (action != "return" and tokens)
        or (action == "return" and token)
        or (action != "list" and int(offset) != 0)
    ):
        raise _error(400)

    args["browser"] = form["_csrf"]
    try:
        if action == "list":
            data = await list_folder_choices(**args, caller=SETTINGS_CALLER, token=token, offset=int(offset))
        elif action == "return":
            data = {"refs": await return_folder_choices(**args, caller=SETTINGS_CALLER, tokens=tokens, access=access)}
        else:
            data = await edit_folder_choice(**args, token=token, restore=action == "restore")
            data.update(scope=form["scope"], csrf=form["_csrf"])
    except ConnectionDenied:
        raise _error(404) from None
    except FolderPolicyConflict:
        raise _error(409) from None
    except FolderPolicyInputError:
        raise _error(400) from None
    except (DBAPIError, MetadataError):
        raise _error(503) from None
    return _selection_response(data)
