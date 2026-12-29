"""LIST-only adapter between the task editor and the shared folder dialog."""

import hashlib
import json
import re
import secrets

from fastapi import HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.models import WorkspaceConnection
from app.models.managers.file_catalog_manager import _policy_key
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


async def _stamp(session, identity, task_id, revision, connection_id, key, draft):
    row = await session.get(WorkspaceConnection, connection_id, populate_existing=True)
    if row is None:
        raise ConnectionDenied()
    payload = [*identity[:2], task_id, revision, connection_id, key, draft, _policy_key(row.config)]
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


async def require_confirmed(session, identity, task_id, folders, form, browser_session, *, creating):
    """Existing pins survive edits. Only new Yandex inputs require a recent dialog return."""
    from app.web.task_editor import _decode_editor_plan, _selected_disks

    revision = "new"
    existing = []
    if not creating:
        task = await task_service._task(session, task_id, identity)
        if task.owner_user_id != identity[1]:
            raise PermissionError("task_update_denied")
        stored = await execution_plan_service._revision(session, task)
        revision = str(stored.revision if stored else 0)
        existing = _decode_editor_plan(stored).get("disk_key", [])
        if (
            isinstance(existing, list)
            and len(existing) > 1
            and form.get("remove_unavailable") != "yes"
            and not await _selected_disks(session, identity, existing)
        ):
            raise ValueError("disk_removal_required")
        if isinstance(existing, str):
            existing = [existing]
    staged = {}
    for folder in folders:
        if folder["provider"] != "yandex_disk" or folder["disk_key"] in existing:
            continue
        stamp = await _stamp(
            session,
            identity,
            0 if creating else task_id,
            revision,
            folder["binding"]["resource_id"],
            folder["disk_key"],
            form.get("disk_draft", ""),
        )
        if (browser_session or {}).get("task_folder_returns", {}).get(stamp) != form.get("disk_draft", ""):
            raise ValueError("disk_confirmation_required")
        if creating:
            # A new-task preview continues through /compose on its allocated task.
            next_stamp = await _stamp(
                session,
                identity,
                task_id,
                "0",
                folder["binding"]["resource_id"],
                folder["disk_key"],
                form["disk_draft"],
            )
            staged[next_stamp] = form["disk_draft"]
    if staged:
        receipts = {**browser_session["task_folder_returns"], **staged}
        browser_session["task_folder_returns"] = dict(list(receipts.items())[-16:])


async def picker(request: Request, connection_id: int, form):
    if any(not isinstance(value, str) or len(value) > 2048 for value in form.values()):
        raise HTTPException(400)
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
    draft = form.get("draft", "")
    if action == "open" and not draft:
        draft = secrets.token_hex(16)
    if not re.fullmatch(r"[a-f0-9]{32}", draft):
        raise HTTPException(403)
    stamp = ""
    browser = form.get("browser", "")

    async def load_scope(session, *, tenant_id, actor_id, connection_id):
        nonlocal stamp, browser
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
        if not bindings:
            raise ConnectionDenied()
        stamp = await _stamp(session, identity, task_id, revision, connection_id, form["key"], draft)
        expected = action_token(
            request.session,
            f"task-list:{settings.SECRET_KEY}:{scope}:{stamp}",
            tenant_id=tenant_id,
            actor_id=actor_id,
            connection_id=connection_id,
            object_id=1,
        )
        if action == "open":
            browser = expected
        elif not secrets.compare_digest(expected.encode(), browser.encode()):
            raise ConnectionDenied()
        return TaskFolderScope(stamp, bindings)

    args.update(browser=scope if action == "open" else browser, caller=TaskFolderCaller(scope, load_scope))
    try:
        if action == "open":
            view = await task_folder_scope(**args)
            return _selection_response(dict(view, csrf=browser, scope=scope, draft=draft))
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
        receipts = request.session.get("task_folder_returns", {})
        receipts.pop(stamp, None)
        receipts[stamp] = draft
        request.session["task_folder_returns"] = dict(list(receipts.items())[-16:])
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
