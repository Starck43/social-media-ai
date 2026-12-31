"""Private, explicit, owner-only creation of a bounded UTF-8 file after a manual run."""

import asyncio
import unicodedata
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256

from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import get_current_user
from app.core.pii import PIIError
from app.core.tenant_context import is_bypass
from app.integrations.file_workspace.policy import FileOperation, _components
from app.integrations.file_workspace.yandex_create import MAX_CREATE_BYTES, YandexCreateClient
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.models import Job, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.file_catalog_manager import _cloud_policy, _path, _policy_key
from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize, _connection
from app.models.managers.yandex_disk_grant import _decode, access_token, disk_client, write_granted
from app.models.planner import TaskRun
from app.services.connections.visibility import provider_allowed
from app.services.file_workspace.yandex_oauth import write_configured
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import authorize_task_run
from app.services.task_run_effect_claim import disk_create_receipt, effect_identity, settle_disk_create
from app.services.task_run_effect_preview import disk_create_confirmation
from app.utils.crypto import decrypt_secret


def disk_create_enabled():
    return settings.YANDEX_DISK_CREATE_ENABLED and write_configured() and not is_bypass()


def _eligible_run(task, actor, current, run, job):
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
        return False
    from app.services.task_run_worker import _snapshot

    try:
        plan, _ = _snapshot(run)
    except (PIIError, ValueError, KeyError, TypeError):
        return False
    return not plan.dry_run and plan.effect_preview is None and plan.effect_rehearsal is None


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


async def disk_create_runs(session, task, identity, runs, jobs):
    """Read-only history hint. Never fetch provider metadata during polling."""
    if not disk_create_enabled() or task.owner_user_id != identity[1] or not runs:
        return set()
    try:
        await authorize_task_run(session, task.id, member_channel="web")
        current = await execution_plan_service._revision(session, task)
        eligible = {run.id for run in runs if _eligible_run(task, identity[1], current, run, jobs.get(run.job_id))}
        if eligible and await _folder_choices(session, task, identity[1]):
            return eligible
    except PermissionError:
        pass
    return set()


async def disk_create_folders(task_id, run_id):
    if not disk_create_enabled():
        raise ConnectionDenied()
    async with async_session_maker() as session, session.begin():
        task = await authorize_task_run(session, task_id, member_channel="web")
        actor = get_current_user().id
        current = await execution_plan_service._revision(session, task)
        run = await session.scalar(select(TaskRun).filter_by(id=run_id, tenant_id=task.tenant_id, task_id=task_id))
        job = await session.scalar(select(Job).filter_by(id=run.job_id, tenant_id=task.tenant_id)) if run else None
        if not _eligible_run(task, actor, current, run, job):
            raise ConnectionDenied()
        return await _folder_choices(session, task, actor)


@dataclass(frozen=True, slots=True, repr=False)
class DiskCreateRequest:
    task_id: int
    run_id: int
    connection_id: int
    name: str
    text: str

    def payload(self):
        try:
            if (
                any(type(item) is not int or item <= 0 for item in (self.task_id, self.run_id, self.connection_id))
                or type(self.name) is not str
                or self.name != self.name.strip()
                or not self.name.endswith(".txt")
                or len(self.name) <= 4
                or len(self.name.encode()) > 255
                or unicodedata.normalize("NFC", self.name) != self.name
                or _components("/" + self.name) != (self.name,)
                or type(self.text) is not str
                or "\0" in self.text
                or not 1 <= len(self.text) <= MAX_CREATE_BYTES
                or len(self.text.encode()) > MAX_CREATE_BYTES
            ):
                raise ValueError
            return self.text.encode()
        except ValueError:
            raise ValueError("disk_create_invalid") from None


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
    folder: tuple[str, int]
    key: str
    intent: str
    approval: str

    async def receipt(self, *, start=False):
        return await disk_create_receipt(self.session, self.run, self.job, self.key, self.intent, start=start)


class DiskCreateService:
    def __init__(self, *, _client=None):
        self._client = _client or YandexCreateClient()

    @asynccontextmanager
    async def _scope(self, request):
        if not disk_create_enabled() or type(request) is not DiskCreateRequest:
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
            if not _eligible_run(task, actor, current, run, job):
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
            return {
                "operation": "yandex_disk.create",
                "overwrite": False,
                "connection_id": request.connection_id,
                "folder": scope.root,
                "target": scope.path,
                "folder_revision": scope.folder[1],
                "task_id": scope.run.task_id,
                "run_id": scope.run.id,
                "revision": scope.run.revision,
                "size": len(scope.payload),
                "sha256": sha256(scope.payload).hexdigest(),
                "scope": "selected_folder_only",
                "oauth_scope": "whole_disk_read_write",
                "confirmation": disk_create_confirmation(scope.approval),
            }

    async def confirm(self, request, *, confirmation, approved):
        if approved is not True or not isinstance(confirmation, str) or not confirmation:
            raise PermissionError("disk_create_preview_required")
        async with self._scope(request) as scope:
            disk_create_confirmation(scope.approval, supplied=confirmation)
            await scope.receipt(start=True)
        # The unique start is durable before any ticket request. Only this
        # coroutine can dispatch. A crash leaves a read-only recovery path.
        async with self._scope(request) as scope:
            disk_create_confirmation(scope.approval, supplied=confirmation)
            row = await scope.receipt()
            if row.state != "started":
                raise PermissionError("disk_create_already_claimed")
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
            try:
                matches = await self._client.matches(_live_token(scope.ciphertext), scope.path, scope.payload)
            except MetadataError:
                return "unknown"
            if not matches:
                return "unknown"
            await settle_disk_create(scope.session, row, "content_verified")
            return "content_verified"
