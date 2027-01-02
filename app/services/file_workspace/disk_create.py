"""Private, explicit, owner-only creation of a bounded UTF-8 file after a manual run."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256

from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import get_current_user
from app.core.pii import PIIError
from app.core.tenant_context import is_bypass
from app.integrations.file_workspace.plain_text import create_text_payload
from app.integrations.file_workspace.policy import FileOperation, _components
from app.integrations.file_workspace.yandex_create import YandexCreateClient
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.integrations.google_drive.connection import DriveError, _create_confirmation, google_drive_configured
from app.models import Job, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.file_catalog_manager import _cloud_policy, _path, _policy_key
from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize, _connection
from app.models.managers.yandex_disk_grant import _decode, access_token, disk_client, write_granted
from app.models.planner import TaskRun
from app.services.connections.visibility import provider_allowed
from app.services.file_workspace.drive_tasks import DriveFolder, drive_folders
from app.services.file_workspace.yandex_oauth import write_configured
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import authorize_task_run
from app.services.task_run_effect_claim import disk_create_receipt, effect_identity, settle_disk_create
from app.services.task_run_effect_preview import disk_create_confirmation
from app.utils.crypto import decrypt_secret


def disk_create_enabled():
    return settings.YANDEX_DISK_CREATE_ENABLED and write_configured() and not is_bypass()


def drive_create_enabled():
    return google_drive_configured() and not is_bypass()


def _eligible_plan(task, actor, current, run, job):
    if (
        not current
        or not run
        or not job
        or actor != task.owner_user_id
        or task.status in {"done", "cancelled"}
        or task.paused_at
        or run.tenant_id != task.tenant_id
        or run.task_id != task.id
        or run.status != "done"
        or run.manual_actor_id != actor
        or run.principal_id != actor
        or run.revision != current.revision
        or not run.admitted_inputs_encrypted
        or job.id != run.job_id
        or job.tenant_id != task.tenant_id
        or job.task_run_id != run.id
        or job.job_type != "task.execute"
        or job.status != "done"
        or job.initiated_by_user_id != actor
        or not job.started_at
        or job.attempts < 1
    ):
        return None
    from app.services.task_run_worker import _snapshot

    try:
        plan, _ = _snapshot(run)
    except (PIIError, ValueError, KeyError, TypeError):
        return None
    return plan if not plan.dry_run and plan.effect_preview is None and plan.effect_rehearsal is None else None


def _write_root(connection):
    policy, root = _cloud_policy(connection)
    if (
        not _components(root)
        or connection.state != "verified"
        or connection.config["file_policy"].get("write_consent") is not True
        or not all(policy.permits(root, op) for op in (FileOperation.LIST, FileOperation.READ))
    ):
        raise ConnectionDenied()
    return policy, root


async def _folder_choices(session, task, actor):
    await _authorize(session, task.tenant_id, actor, write=True, require_source_view=True)
    if not await provider_allowed(session, actor, "yandex_disk"):
        raise ConnectionDenied()
    rows = await session.execute(
        select(WorkspaceConnection, WorkspaceConnectionSecret.secret_encrypted)
        .join(WorkspaceConnectionSecret, WorkspaceConnectionSecret.connection_id == WorkspaceConnection.id)
        .filter(
            WorkspaceConnection.tenant_id == task.tenant_id,
            WorkspaceConnection.owner_user_id == actor,
            WorkspaceConnection.provider_id == "yandex_disk",
            WorkspaceConnection.is_active.is_(True),
            WorkspaceConnection.state == "verified",
        )
        .order_by(WorkspaceConnection.id)
    )
    options = []
    for connection, ciphertext in rows:
        try:
            _, root = _write_root(connection)
            _live_token(ciphertext)
        except ConnectionDenied:
            continue
        options.append((connection.id, root, f"Подключение №{connection.id}"))
    return options


def _has_drive(plan):
    return any(binding.capability == "google_drive.folders.list" for binding in plan.bindings)


async def _drive_choices(session, task, actor, run, current, plan):
    # Never substitute another disk for a missing or read-only Drive destination.
    return [
        (f"{f.row.id}:{f.binding}", f"Google Диск · {f.label}", f"Папка · {f.folder_id[-8:]}")
        for f in await drive_folders(session, task, actor, run, current, plan=plan)
        if f.permits("read_write")
    ]


async def disk_create_runs(session, task, identity, runs, jobs):
    """Read-only history hint. Never fetch provider metadata during polling."""
    if not (disk_create_enabled() or drive_create_enabled()) or task.owner_user_id != identity[1] or not runs:
        return set()
    eligible = set()
    try:
        await authorize_task_run(session, task.id, member_channel="web")
        current = await execution_plan_service._revision(session, task)
        yandex = None
        for run in runs:
            plan = _eligible_plan(task, identity[1], current, run, jobs.get(run.job_id))
            if not plan:
                continue
            try:
                if _has_drive(plan):
                    if await _drive_choices(session, task, identity[1], run, current, plan):
                        eligible.add(run.id)
                elif disk_create_enabled():
                    if yandex is None:
                        yandex = await _folder_choices(session, task, identity[1])
                    if yandex:
                        eligible.add(run.id)
            except (PermissionError, DriveError, ValueError, PIIError, KeyError, TypeError):
                continue
    except PermissionError:
        pass
    return eligible


async def disk_create_folders(task_id, run_id):
    if not (disk_create_enabled() or drive_create_enabled()):
        raise ConnectionDenied()
    async with async_session_maker() as session, session.begin():
        task = await authorize_task_run(session, task_id, member_channel="web")
        actor = get_current_user().id
        current = await execution_plan_service._revision(session, task)
        run = await session.scalar(select(TaskRun).filter_by(id=run_id, tenant_id=task.tenant_id, task_id=task_id))
        job = await session.scalar(select(Job).filter_by(id=run.job_id, tenant_id=task.tenant_id)) if run else None
        plan = _eligible_plan(task, actor, current, run, job)
        if not plan:
            raise ConnectionDenied()
        if _has_drive(plan):
            return await _drive_choices(session, task, actor, run, current, plan)
        if not disk_create_enabled():
            raise ConnectionDenied()
        return await _folder_choices(session, task, actor)


@dataclass(frozen=True, slots=True, repr=False)
class DiskCreateRequest:
    task_id: int
    run_id: int
    connection_id: int
    name: str
    text: str
    binding: str = ""

    @property
    def choice(self):
        return f"{self.connection_id}:{self.binding}" if self.binding else str(self.connection_id)

    def payload(self):
        if any(type(item) is not int or item <= 0 for item in (self.task_id, self.run_id, self.connection_id)):
            raise ValueError("disk_create_invalid")
        return create_text_payload(self.name, self.text)


def _live_token(ciphertext):
    try:
        grant = decrypt_secret(ciphertext)
        if write_granted(grant) and _decode(grant)["client_id"] == disk_client(True)[0]:
            return access_token(grant)
    except (ValueError, RuntimeError, TypeError, AttributeError, MetadataError):
        pass
    raise ConnectionDenied()


@dataclass(frozen=True, slots=True, repr=False)
class _Scope:
    session: object
    run: TaskRun
    job: Job
    root: str
    path: str
    payload: bytes
    ciphertext: str
    folder: tuple[str, int | str]
    key: str
    intent: str
    approval: str
    drive: DriveFolder | None = None

    def verify(self, confirmation):
        if self.drive:
            try:
                return _create_confirmation([self.approval], supplied=confirmation)
            except DriveError:
                raise PermissionError("disk_create_preview_required") from None
        disk_create_confirmation(self.approval, supplied=confirmation)

    async def receipt(self, *, start=False):
        return await disk_create_receipt(self.session, self.run, self.job, self.key, self.intent, start=start)


class DiskCreateService:
    def __init__(self, *, _client=None):
        self._client = _client or YandexCreateClient()

    @asynccontextmanager
    async def _scope(self, request):
        if type(request) is not DiskCreateRequest or not (
            drive_create_enabled() if request.binding else disk_create_enabled()
        ):
            raise PermissionError("disk_create_disabled")
        payload = request.payload()
        async with asyncio.timeout(25), async_session_maker() as session, session.begin():
            task = await authorize_task_run(session, request.task_id, lock=True, member_channel="web")
            actor = get_current_user().id
            tenant = task.tenant_id
            if actor != task.owner_user_id or task.status in {"done", "cancelled"} or task.paused_at:
                raise ConnectionDenied()
            await _authorize(session, tenant, actor, write=True, require_source_view=True)
            current = await execution_plan_service._revision(session, task)
            job = await session.scalar(
                select(Job)
                .filter_by(
                    tenant_id=tenant,
                    task_run_id=request.run_id,
                    job_type="task.execute",
                    initiated_by_user_id=actor,
                    status="done",
                )
                .with_for_update()
            )
            if not job or not job.started_at or job.attempts < 1:
                raise ConnectionDenied()
            run = await session.scalar(
                select(TaskRun)
                .filter_by(
                    id=request.run_id,
                    tenant_id=tenant,
                    task_id=task.id,
                    manual_actor_id=actor,
                    principal_id=actor,
                    status="done",
                    job_id=job.id,
                )
                .with_for_update()
            )
            plan = _eligible_plan(task, actor, current, run, job)
            if not plan:
                raise ConnectionDenied()
            if _has_drive(plan):
                folders = await drive_folders(session, task, actor, run, current, plan=plan)
                drive = next(
                    (f for f in folders if f.binding == request.binding and f.row.id == request.connection_id), None
                )
                if not drive or not drive.permits("read_write"):
                    raise ConnectionDenied()
                config = drive.row.config
                key = effect_identity(
                    "google-drive-create-v1", tenant, actor, config["root_id"], drive.folder_id, request.name
                )
                intent = effect_identity(
                    key,
                    task.id,
                    run.id,
                    run.revision,
                    run.fingerprint,
                    request.choice,
                    sha256(payload).hexdigest(),
                    _policy_key(config),
                )
                approval = effect_identity(intent, task.version)
                yield _Scope(
                    session,
                    run,
                    job,
                    drive.label,
                    f"Google Диск · {drive.label}/{request.name}",
                    payload,
                    "",
                    (drive.folder_id, config["grant_revision"]),
                    key,
                    intent,
                    approval,
                    drive,
                )
                return
            if request.binding:
                raise ConnectionDenied()
            connection = await _connection(session, tenant, actor, request.connection_id)
            policy, root = _write_root(connection)
            path = _path(root + "/" + request.name)
            if not all(policy.permits(path, op) for op in (FileOperation.LIST, FileOperation.READ)):
                raise ConnectionDenied()
            secret = await session.get(WorkspaceConnectionSecret, connection.id, with_for_update=True)
            if not secret or not secret.secret_encrypted:
                raise ConnectionDenied()
            ciphertext = secret.secret_encrypted
            folder = await self._client.folder(_live_token(ciphertext), root)
            # A mount key is not a stable provider account ID. Fence this path
            # across remounts and folder replacements, even for another run.
            key = effect_identity("disk-create-v1", tenant, actor, path)
            intent = effect_identity(
                key,
                folder[0],
                task.id,
                run.id,
                run.revision,
                run.fingerprint,
                connection.id,
                connection.account_key,
                sha256(payload).hexdigest(),
            )
            approval = effect_identity(intent, task.version, folder[1], _policy_key(connection.config), ciphertext)
            yield _Scope(session, run, job, root, path, payload, ciphertext, folder, key, intent, approval)

    async def preview(self, request):
        async with self._scope(request) as scope:
            if scope.drive:
                async with scope.drive.open(scope.session, "read_write") as (_, api, root):
                    file_id = await api.prepare_create(root, scope.drive.folder_id, request.name, request.text)
                token = _create_confirmation([scope.approval], generated_id=file_id)
            else:
                token = disk_create_confirmation(scope.approval)
            return {
                "operation": "google_drive.create" if scope.drive else "yandex_disk.create",
                "overwrite": False,
                "connection_id": request.connection_id,
                "folder": scope.root,
                "target": scope.path,
                "folder_revision": scope.folder[1] if not scope.drive else scope.drive.folder_id[-8:],
                "task_id": scope.run.task_id,
                "run_id": scope.run.id,
                "revision": scope.run.revision,
                "size": len(scope.payload),
                "sha256": sha256(scope.payload).hexdigest(),
                "scope": "selected_folder_only",
                "oauth_scope": "drive_read_and_file" if scope.drive else "whole_disk_read_write",
                "confirmation": token,
            }

    async def confirm(self, request, *, confirmation, approved):
        if approved is not True or not isinstance(confirmation, str) or not confirmation:
            raise PermissionError("disk_create_preview_required")
        async with self._scope(request) as scope:
            scope.verify(confirmation)
            await scope.receipt(start=True)
        # The unique start is durable before any ticket request. Only this
        # coroutine can dispatch. A crash leaves a read-only recovery path.
        async with self._scope(request) as scope:
            file_id = scope.verify(confirmation)
            row = await scope.receipt()
            if row.state != "started":
                raise PermissionError("disk_create_already_claimed")
            if scope.drive:
                try:
                    async with scope.drive.open(scope.session, "read_write") as (_, api, root):
                        await api.create_text(
                            root,
                            scope.drive.folder_id,
                            request.name,
                            request.text,
                            file_id,
                            before_upload=lambda: scope.verify(confirmation),
                        )
                except DriveError as exc:
                    if exc.code != "drive_name_conflict":
                        return "unknown"
                    result = "conflict"
                else:
                    result = "created"
                await settle_disk_create(scope.session, row, result)
                return result
            token = _live_token(scope.ciphertext)

            async def before_put():
                if await self._client.folder(token, scope.root) != scope.folder:
                    raise PermissionError("disk_create_folder_changed")
                # Membership, policy, task, input and credential rows are still locked.
                if not disk_create_enabled():
                    raise ConnectionDenied()
                _live_token(scope.ciphertext)
                disk_create_confirmation(scope.approval, supplied=confirmation)

            try:
                result = await self._client.create(token, scope.path, scope.payload, before_put=before_put)
            except MetadataError:
                return "unknown"
            if result in {"conflict", "created"}:
                await settle_disk_create(scope.session, row, result)
            return result

    async def reconcile(self, request):
        """Observe only. Matching bytes establish the desired state, never who wrote it."""
        async with self._scope(request) as scope:
            row = await scope.receipt()
            if row.state == "settled":
                return row.step_name.removeprefix("disk.create.")
            if row.state != "started":
                raise PermissionError("disk_create_receipt_mismatch")
            if scope.drive:
                # A name need not be unique in Drive. No lookup by name or retry after ambiguity.
                return "unknown"
            try:
                matches = await self._client.matches(_live_token(scope.ciphertext), scope.path, scope.payload)
            except MetadataError:
                return "unknown"
            if not matches:
                return "unknown"
            await settle_disk_create(scope.session, row, "content_verified")
            return "content_verified"
