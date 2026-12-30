"""Private, explicit, owner-only creation of a bounded UTF-8 file after a manual run."""

import asyncio
import unicodedata
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256

from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.permissions import get_current_user
from app.core.tenant_context import is_bypass
from app.integrations.file_workspace.policy import FileOperation, _components
from app.integrations.file_workspace.yandex_create import MAX_CREATE_BYTES, YandexCreateClient
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.models import Job, WorkspaceConnectionSecret
from app.models.managers.file_catalog_manager import _cloud_policy, _path, _policy_key
from app.models.managers.workspace_connection_manager import ConnectionDenied, _authorize, _connection
from app.models.managers.yandex_disk_grant import _decode, access_token, disk_client, write_granted
from app.models.planner import TaskRun
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import authorize_task_run
from app.services.task_run_effect_claim import disk_create_receipt, effect_identity, settle_disk_create
from app.services.task_run_effect_preview import disk_create_confirmation
from app.utils.crypto import decrypt_secret

# No configuration switch or request flag. Live dual-client verification and
# independent activation review must precede wiring the production transport.
DISK_CREATE_ENABLED = False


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
        if not DISK_CREATE_ENABLED or is_bypass() or type(request) is not DiskCreateRequest:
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
            if not current or not run or current.revision != run.revision:
                raise ConnectionDenied()
            from app.services.task_run_worker import _snapshot

            plan, _ = _snapshot(run)
            if plan.dry_run or plan.effect_preview is not None or plan.effect_rehearsal is not None:
                raise ConnectionDenied()
            connection = await _connection(session, tenant, actor, request.connection_id)
            policy, root = _cloud_policy(connection)
            path = _path(root + "/" + request.name)
            if (
                not _components(root)
                or connection.state != "verified"
                or connection.config["file_policy"].get("write_consent") is not True
                or not all(
                    policy.permits(target, op)
                    for target in (root, path)
                    for op in (FileOperation.LIST, FileOperation.READ)
                )
            ):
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
