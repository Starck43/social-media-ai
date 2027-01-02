"""Private Google Drive run evidence. A stored observation is not a grant."""

import json
from dataclasses import dataclass

from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.pii import PIIError, decrypt_pii
from app.integrations.catalog.task_capabilities import Direction
from app.integrations.google_drive.connection import (
    DriveError,
    google_drive_connection,
    require_access,
    task_folders,
)
from app.integrations.task_resources import ScopedResource, resolve_task_resource
from app.models import WorkspaceConnection
from app.models.managers.file_catalog_manager import _policy_key
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.models.planner import TaskRun
from app.services.planner.canonical_tasks import task_service
from app.services.task_execution_plans import _permits, execution_plan_service
from app.types import ActionType


@dataclass(frozen=True, repr=False)
class DriveFolder:
    row: WorkspaceConnection
    binding: str
    folder_id: str
    label: str
    observations: list
    truncated: bool

    def permits(self, access):
        try:
            require_access(self.row, self.folder_id, access)
        except DriveError:
            return False
        return True

    def open(self, session, access):
        return google_drive_connection.locked_api(session, self.row, folder_id=self.folder_id, required=access)


async def drive_folders(session, task, actor, run, current, *, plan=None):
    """Caller has checked the task, user and tenant. Never fetch provider data during polling."""
    if (
        not run
        or run.status != "done"
        or run.task_id != task.id
        or run.tenant_id != task.tenant_id
        or actor != task.owner_user_id
        or actor != run.principal_id
        or not run.admitted_inputs_encrypted
        or not current
        or current.revision != run.revision
        or not (run.result or {}).get("evidence")
    ):
        return []
    from app.services.task_run_worker import _snapshot

    if plan is None:
        plan, _ = _snapshot(run)
    bindings = {b.name: b for b in plan.bindings if b.capability == "google_drive.folders.list"}
    if plan.dry_run or not bindings:
        return []
    (step,) = plan.steps
    if run.result["steps"].get(step.name, {}).get("status") != "done":
        return []
    evidence = json.loads(decrypt_pii(run.result["evidence"][step.name]))
    folders = []
    for entry in evidence:
        item = bindings.get(entry["binding"])
        if (
            not item
            or item.name not in step.bindings
            or entry["status"] != "done"
            or entry["provider"] != "google_drive"
            or entry["folder"] != item.path
            or entry["connection_id"] != item.resource_id
        ):
            continue
        resource = await resolve_task_resource(
            session,
            tenant_id=task.tenant_id,
            actor_id=actor,
            capability_id=item.capability,
            direction=Direction.READ,
            selection=item.selection(),
            operation=step.operation,
        )
        if not isinstance(resource, ScopedResource):
            continue
        row = await session.get(WorkspaceConnection, item.resource_id)
        if row is None or _policy_key(row.config) != entry["policy"]:
            continue
        folder = task_folders(row)[item.path]
        name = " / ".join(node["name"] for node in folder.get("path", ())) or folder["name"]
        folders.append(DriveFolder(row, item.name, item.path, name, entry["drive_files"], entry["truncated"]))
    return folders


async def drive_summaries(session, identity, task, runs):
    """Expose counts, not stale names or provider IDs. File metadata requires an explicit fresh check."""
    if task.owner_user_id != identity[1] or not _permits(identity, "source", ActionType.VIEW):
        return []
    candidates = [
        run
        for run in reversed(runs)
        if any(
            source.get("provider") == "google_drive"
            for step in (run.result or {}).get("steps", {}).values()
            for source in step.get("sources", [])
            if isinstance(source, dict)
        )
    ]
    if not candidates:
        return []
    current = await execution_plan_service._revision(session, task)
    summaries = []
    for run in candidates[:10]:
        try:
            folders = await drive_folders(session, task, identity[1], run, current)
        except (PIIError, PermissionError, ValueError, KeyError, TypeError, DriveError):
            continue
        for folder in folders:
            summaries.append(
                dict(
                    run_id=run.id,
                    binding=folder.binding,
                    label=folder.label,
                    count=len(folder.observations),
                    truncated=folder.truncated,
                )
            )
    return summaries


async def inspect_drive(task_id, run_id, binding, index=None):
    """Revalidate the exact observed file. Never send its contents to a model or store them."""
    issue = None
    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.VIEW)
        if not _permits(identity, "source", ActionType.VIEW):
            raise ConnectionDenied()
        task = await task_service._task(session, task_id, identity, lock=True)
        current = await execution_plan_service._revision(session, task)
        run = await session.scalar(select(TaskRun).filter_by(id=run_id, tenant_id=identity[0], task_id=task_id))
        folders = await drive_folders(session, task, identity[1], run, current)
        folder = next((folder for folder in folders if folder.binding == binding), None)
        if folder is None or (
            index is not None and (type(index) is not int or not 0 <= index < len(folder.observations))
        ):
            raise ConnectionDenied()
        try:
            async with folder.open(session, "list" if index is None else "read") as (_, api, root):
                if index is None:
                    latest, _, _ = await api.task_listing(
                        root, folder.folder_id, max(1, len(folder.observations)), budget=384 * 1024
                    )
                    allowed = {item["id"]: item for item in latest}
                    files = [
                        {"index": i, "name": item["name"], "size": item["size"]}
                        for i, item in enumerate(folder.observations)
                        if allowed.get(item["id"]) == item
                    ]
                    return dict(
                        label=folder.label,
                        files=files,
                        can_read=folder.permits("read"),
                        changed=len(files) != len(folder.observations),
                    )
                item = folder.observations[index]
                document = await api.read_text(root, folder.folder_id, item["id"], expected=item)
                return dict(label=folder.label, document=document)
        except DriveError as exc:
            issue = exc
    # Persist refreshed tokens and reauthorization markers even on provider errors.
    raise issue
