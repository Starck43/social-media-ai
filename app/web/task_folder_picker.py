"""LIST-only adapter between the task editor and the shared folder dialog."""

import json
import re
import secrets

from fastapi import HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.services.file_workspace.action_forms import action_token
from app.services.file_workspace.folder_permissions import FolderPolicyConflict, FolderPolicyInputError
from app.services.file_workspace.folder_scopes import (
    TaskFolderCaller,
    TaskFolderScope,
    list_folder_choices,
    return_folder_choices,
    task_folder_scope,
)
from app.services.task_source_eligibility import disk_choice_key, disk_choices
from app.types import ActionType
from app.web.folder_permissions import _selection_response
from app.web.task_editor import _allowed, execution_plan_service, task_service


async def picker(request: Request, connection_id: int, form):
    actor = request.state.web_user
    tenant_id = request.state.tenant_id
    action = form.get("action")
    if (
        not actor
        or not tenant_id
        or action not in ("open", "list", "return")
        or form.get("access") != "list"
        or request.query_params
        or not 0 < connection_id <= 2147483647
        or not re.fullmatch(r"[0-9]{1,10}", form.get("task_id", ""))
        or not re.fullmatch(r"[a-f0-9]{64}", form.get("key", ""))
    ):
        raise HTTPException(400)
    task_id = int(form["task_id"])
    scope = secrets.token_hex(16) if action == "open" else form.get("scope", "")
    if not re.fullmatch(r"[a-f0-9]{32}", scope):
        raise HTTPException(403)
    args = dict(tenant_id=tenant_id, actor_id=actor.id, connection_id=connection_id)
    browser = action_token(
        request.session, f"task-list:{settings.SECRET_KEY}:{scope}:{task_id}:{form['key']}", **args, object_id=1
    )
    if action != "open" and not secrets.compare_digest(browser.encode(), form.get("browser", "").encode()):
        raise HTTPException(403)

    async def load_scope(session, *, tenant_id, actor_id, connection_id):
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        if (
            identity[:2] != (tenant_id, actor_id)
            or not _allowed("plannertask", ActionType.VIEW)
            or not _allowed("source", ActionType.VIEW)
        ):
            raise ConnectionDenied()
        revision = "new"
        if task_id:
            task = await task_service._task(session, task_id, identity)
            if (
                task.owner_user_id != actor_id
                or task.status in {"done", "cancelled"}
                or task.recurrence_source != "planner"
            ):
                raise ConnectionDenied()
            stored = await execution_plan_service._revision(session, task)
            revision = str(stored.revision if stored else 0)
        elif not _allowed("plannertask", ActionType.CREATE):
            raise ConnectionDenied()
        folders, _ = await disk_choices(session, identity)
        bindings = tuple(
            row["binding"]
            for row in folders
            if row["provider"] == "yandex_disk"
            and row["binding"]["resource_id"] == connection_id
            and row["disk_key"] == form["key"]
        )
        return TaskFolderScope(revision, bindings)

    args.update(browser=browser, caller=TaskFolderCaller(scope, load_scope))
    try:
        if action == "open":
            view = await task_folder_scope(**args)
            return _selection_response(dict(view, csrf=browser, scope=scope))
        if action == "list":
            if not re.fullmatch(r"[0-9]{1,6}", form.get("offset", "")):
                raise HTTPException(400)
            return _selection_response(
                await list_folder_choices(**args, token=form.get("choice", ""), offset=int(form["offset"]))
            )
        tokens = json.loads(form["choices"])
        selection = await return_folder_choices(**args, tokens=tokens, access="list")
        if [disk_choice_key(b) for b in selection.bindings] != [form["key"]]:
            raise ConnectionDenied()
        return _selection_response({"refs": selection.refs})
    except (
        ConnectionDenied,
        PermissionError,
        LookupError,
        ValueError,
        RecursionError,
        FolderPolicyConflict,
        FolderPolicyInputError,
    ):
        raise HTTPException(403, "Проверьте доступ к папке.") from None
    except (SQLAlchemyError, MetadataError):
        raise HTTPException(503) from None
