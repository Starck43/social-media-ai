"""Offline editor, admission and provider boundaries for selected Drive folders."""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient
from pydantic import SecretStr

from app.core import database
from app.core.config import settings
from app.core.pii import encrypt_pii
from app.integrations import task_resources as resources
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.catalog.task_capabilities import Direction
from app.integrations.google_drive import connection
from app.models import Job, Tenant, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.planner import TaskRun
from app.services import task_run_worker
from app.services import task_source_eligibility as eligibility
from app.services.execution_plan_contracts import parse_execution_plan
from app.services.file_workspace import disk_create as create
from app.services.file_workspace import drive_tasks as drive
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_disk import list_disk_folder
from app.web import task_editor
from tests.shared.drive_task_transport import mount_drive

__source_only__ = True
pytestmark = pytest.mark.asyncio
IDENTITY = (7, 101, "owner")


@pytest.fixture
def slot(monkeypatch):
    for name in ("CREDENTIALS_KEY", "PII_ENCRYPTION_KEYS", "PII_INDEX_KEY"):
        monkeypatch.setattr(settings, name, Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "GOOGLE_DRIVE_CLIENT_ID", "task-fixture")
    monkeypatch.setattr(settings, "GOOGLE_DRIVE_CLIENT_SECRET", SecretStr("fixture"))
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://fixture.test")
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    for module in (resources, connection):
        monkeypatch.setattr(module, "_authorize", AsyncMock())
        monkeypatch.setattr(module, "provider_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(eligibility, "hidden_providers", AsyncMock(return_value=frozenset()))
    monkeypatch.setattr(task_editor, "_allowed", lambda *_: True)
    row = WorkspaceConnection(
        id=41,
        tenant_id=7,
        owner_user_id=101,
        provider_id="google_drive",
        platform="google_drive",
        account_key="my_drive",
        auth_method="oauth2",
        schema_version=CATALOG_VERSION,
        state="verified",
        is_active=True,
        label="Google Диск",
        config={
            "root_id": "home",
            "grant_revision": "a" * 32,
            "drive_scope": connection.SCOPE,
            "selected_folders": [
                {"id": "chosen", "name": "Reports", "access": "list"},
                {"id": "another", "name": "Reports", "access": "list"},
            ],
        },
    )
    tenant = SimpleNamespace(is_active=True, plan="business", plan_expires_at=None)

    secret = WorkspaceConnectionSecret(connection_id=row.id)
    state = SimpleNamespace(row=row, tenant=tenant, secret=secret)

    class Session:
        def begin(self):
            return nullcontext()

        async def execute(self, query):
            params = list(query.compile().params.values())
            assert params[2:] == ["google_drive", "oauth2", "my_drive"]
            return SimpleNamespace(scalar_one_or_none=lambda: row if params[:2] == [7, 101] else None)

        async def scalars(self, query):
            assert "workspace_connections" in str(query)
            return [row]

        async def scalar(self, query):
            if query.column_descriptions[0]["entity"] is TaskRun:
                return state.run
            if query.column_descriptions[0]["entity"] is Job:
                return state.job
            assert "workspace_connection_secrets" in str(query)
            return row.id

        async def get(self, model, key, **kwargs):
            if model is WorkspaceConnectionSecret:
                return secret
            if model is WorkspaceConnection:
                assert key == row.id
                return row
            assert model is Tenant and key in (7, 8)
            return tenant

    state.session = Session()
    return state


async def bind(slot):
    choices, limited = await eligibility.disk_choices(slot.session, IDENTITY)
    assert not limited and len(choices) == 2
    assert choices[0]["disk_key"] != choices[1]["disk_key"]
    assert all("Reports" in choice["disk_name"] for choice in choices)
    form = {"task_type": "documents", "disk_key": choices[0]["disk_key"], "disk_limit": "3"}
    plan, _ = await task_editor.editor_plan(slot.session, IDENTITY, form)
    return form, parse_execution_plan(json.dumps(plan))


async def test_editor_round_trip_is_selection_not_path_or_account_login(slot):
    form, plan = await bind(slot)
    (binding,) = plan.bindings
    assert (binding.capability, binding.resource_id, binding.path) == ("google_drive.folders.list", 41, "chosen")
    assert "my_drive" not in plan.model_dump_json() and "home" not in plan.model_dump_json()
    stored = SimpleNamespace(definition_encrypted=encrypt_pii(json.dumps({"plan": plan.model_dump(mode="json")})))
    reopened = task_editor._decode_editor_plan(stored)
    assert reopened["disk_key"] == form["disk_key"] and reopened["disk_limit"] == "3"
    assert (await task_editor.editor_plan(slot.session, IDENTITY, reopened))[0]["bindings"][0]["path"] == "chosen"


@pytest.mark.parametrize(
    "change",
    [
        "owner",
        "tenant",
        "visibility",
        "revoke",
        "downgrade",
        "expired",
        "revision",
        "account",
        "removed",
        "root",
        "sibling",
        "disabled",
    ],
)
async def test_stale_or_foreign_resource_is_not_authority(slot, change, monkeypatch):
    form, plan = await bind(slot)
    (binding,) = plan.bindings
    tenant_id, actor_id, _ = IDENTITY
    config = slot.row.config
    if change == "owner":
        actor_id += 1
    elif change == "tenant":
        tenant_id += 1
    elif change == "visibility":
        resources.provider_allowed.return_value = False
    elif change == "revoke":
        slot.row.is_active = False
    elif change == "downgrade":
        slot.tenant.plan = "starter"
    elif change == "expired":
        slot.tenant.plan_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    elif change == "revision":
        config["grant_revision"] = "b" * 32
    elif change == "account":
        config["root_id"] = "other"
    elif change == "removed":
        config["selected_folders"].pop(0)
    elif change in {"root", "sibling"}:
        binding = binding.model_copy(update={"path": "home" if change == "root" else "notChosen"})
    else:
        monkeypatch.setattr(settings, "GOOGLE_DRIVE_CLIENT_ID", "")
    result = await resources.resolve_task_resource(
        slot.session,
        tenant_id=tenant_id,
        actor_id=actor_id,
        capability_id=binding.capability,
        direction=Direction.READ,
        selection=binding.selection(),
        operation="disk.list_folder",
    )
    assert isinstance(result, resources.ResolutionIssue)
    if change not in {"root", "sibling"}:
        with pytest.raises(ValueError, match="disk_folder_required"):
            await task_editor.editor_plan(slot.session, (tenant_id, actor_id, "owner"), form)


@pytest.fixture
def environment(slot, monkeypatch):
    slot.task = SimpleNamespace(id=1011, tenant_id=7, owner_user_id=101, version=4, status="active", paused_at=None)
    slot.job = SimpleNamespace(
        id=80,
        tenant_id=7,
        task_run_id=90,
        job_type="task.execute",
        status="done",
        initiated_by_user_id=101,
        started_at=datetime.now(timezone.utc),
        attempts=1,
    )
    slot.current = SimpleNamespace(revision=1)
    for mod in (database, create, drive):
        monkeypatch.setattr(mod, "async_session_maker", lambda: nullcontext(slot.session))
    monkeypatch.setattr(execution_plan_service, "_revision", AsyncMock(return_value=slot.current))
    monkeypatch.setattr(drive.task_service, "action_actor", AsyncMock(return_value=IDENTITY))
    monkeypatch.setattr(drive.task_service, "_task", AsyncMock(return_value=slot.task))
    monkeypatch.setattr(drive, "_permits", lambda *_: True)
    monkeypatch.setattr(create, "authorize_task_run", AsyncMock(return_value=slot.task))
    monkeypatch.setattr(create, "_authorize", AsyncMock())
    monkeypatch.setattr(create, "get_current_user", lambda: SimpleNamespace(id=101))
    slot.receipts = {}

    async def receipt(session, run, job, key, intent, *, start=False):
        if start:
            if key in slot.receipts:
                raise PermissionError("disk_create_already_claimed")
            slot.receipts[key] = SimpleNamespace(state="started", intent=intent)
        row = slot.receipts[key]
        assert row.intent == intent
        return row

    async def settle(session, row, result):
        row.state = "settled"
        row.step_name = f"disk.create.{result}"

    monkeypatch.setattr(create, "disk_create_receipt", receipt)
    monkeypatch.setattr(create, "settle_disk_create", settle)
    mount_drive(monkeypatch, slot)
    return slot


async def execute(slot, grant):
    config = slot.row.config
    config["selected_folders"][0]["access"] = grant
    config["drive_scope"] = connection._GRANT_SCOPES[grant]
    connection._store(slot.secret, "synthetic", "fixture", 600, "task-fixture", config["drive_scope"])
    _, plan = await bind(slot)
    (binding,) = plan.bindings
    (step,) = plan.steps
    check = AsyncMock()
    ctx = task_run_worker.StepContext(90, 7, 101, None, datetime.now(timezone.utc), {}, plan, disk_authorize=check)
    resolved = await resources.resolve_task_resource(
        slot.session,
        tenant_id=7,
        actor_id=101,
        capability_id=binding.capability,
        direction=Direction.READ,
        selection=binding.selection(),
        operation=step.operation,
    )
    output = await list_disk_folder(slot.session, ctx, step, {}, (resolved,))
    assert check.await_count == 2
    assert all(req.method == "GET" and "alt" not in req.url.params for req in slot.calls)
    assert output.count == 1 and "file.txt" not in str(output.coverage) and "chosen" not in str(output.output)
    result = {"steps": {step.name: {"status": "done", "sources": list(output.coverage)}}}
    task_run_worker._record_evidence(result, step, output.evidence)
    slot.run = SimpleNamespace(
        id=90,
        task_id=slot.task.id,
        tenant_id=7,
        principal_id=101,
        manual_actor_id=101,
        revision=1,
        fingerprint="test",
        status="done",
        job_id=80,
        result=result,
        admitted_inputs_encrypted=encrypt_pii(json.dumps({"plan": plan.model_dump(mode="json"), "methodology": {}})),
    )
    assert "file.txt" not in str(result)
    return binding.name


@pytest.mark.parametrize("grant", ["list", "read", "read_write"])
async def test_real_worker_operation_then_explicit_only_read(environment, grant):
    slot = environment
    name = await execute(slot, grant)
    result = await drive.drive_summaries(slot.session, IDENTITY, slot.task, [slot.run])
    assert result == [dict(run_id=90, binding=name, label="Reports", count=1, truncated=False)]
    page = await drive.inspect_drive(slot.task.id, 90, name)
    assert page["files"] == [{"index": 0, "name": "file.txt", "size": 5}]
    assert page["can_read"] is (grant != "list")
    with pytest.raises(PermissionError):
        await drive.inspect_drive(slot.task.id, 90, name, 1)
    assert not any("alt" in r.url.params for r in slot.calls)
    if grant == "list":
        with pytest.raises(connection.DriveError):
            await drive.inspect_drive(slot.task.id, 90, name, 0)
    else:
        assert (await drive.inspect_drive(slot.task.id, 90, name, 0))["document"]["text"] == "hello"
    assert sum("alt" in r.url.params for r in slot.calls) == int(grant != "list")
    assert bool(await create.disk_create_folders(slot.task.id, 90)) is (grant == "read_write")


@pytest.mark.parametrize("change", ["moved", "parent", "rename", "foreign", "removed", "revision"])
async def test_result_revalidation_before_content(environment, change):
    slot = environment
    name = await execute(slot, "read")
    if change == "moved":
        slot.file["parents"] = ["another"]
    elif change == "parent":
        slot.parent["trashed"] = True
    elif change == "rename":
        slot.file["name"] = "different.txt"
    elif change == "foreign":
        slot.run.principal_id += 1
    elif change == "removed":
        slot.row.config["selected_folders"].pop(0)
    else:
        slot.current.revision += 1
    with pytest.raises((PermissionError, connection.DriveError)):
        await drive.inspect_drive(slot.task.id, 90, name, 0)
    assert not any("alt" in r.url.params for r in slot.calls)


@pytest.mark.parametrize(
    "outcome", ["created", "unknown", "conflict", "revoke", "cancel", "wrong_text", "wrong_folder"]
)
async def test_confirmed_drive_create_is_one_shot(environment, outcome):
    slot = environment
    name = await execute(slot, "read_write")
    draft = create.DiskCreateRequest(slot.task.id, 90, slot.row.id, "new.txt", "new text", name)
    service = create.DiskCreateService()
    preview = await service.preview(draft)
    assert preview["operation"] == "google_drive.create" and preview["overwrite"] is False
    assert not slot.receipts and not any(req.method == "POST" for req in slot.calls)
    confirm = dict(approved=outcome != "cancel", confirmation=preview["confirmation"])
    if outcome in ("revoke", "cancel", "wrong_text", "wrong_folder"):
        if outcome == "revoke":
            slot.row.config["grant_revision"] = "changed"
        if outcome == "wrong_text":
            draft = replace(draft, text="changed")
        if outcome == "wrong_folder":
            draft = replace(draft, binding="another")
        with pytest.raises(PermissionError):
            await service.confirm(draft, **confirm)
        assert not slot.receipts
    else:
        slot.timeout = outcome == "unknown"
        slot.conflict = outcome == "conflict"
        assert await service.confirm(draft, **confirm) == outcome
        with pytest.raises(PermissionError, match="already_claimed"):
            await service.confirm(draft, **confirm)
        assert await service.reconcile(draft) == outcome
    assert sum(req.method == "POST" for req in slot.calls) == int(outcome in {"created", "unknown"})


async def test_session_bound_drive_controls(environment):
    from bs4 import BeautifulSoup
    from fastapi import FastAPI

    from app.admin.csrf import SESSION_ID_KEY, CSRFTokenManager
    from app.web.task_disk_create import router

    app = FastAPI()
    from fastapi.staticfiles import StaticFiles

    app.mount("/static", StaticFiles(directory="app/static"), name="static")
    app.include_router(router, prefix="/web")
    app.state.csrf_manager = CSRFTokenManager("fixture-session-key")

    @app.middleware("http")
    async def session(request, call_next):
        request.scope["session"] = {SESSION_ID_KEY: "test-session"}
        return await call_next(request)

    binding = await execute(environment, "read_write")
    data = {"binding": binding, "_csrf": app.state.csrf_manager.generate_token(session_id="test-session")}
    path = "/web/tasks/1011/runs/90"
    async with AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://fixture.test") as web:
        assert (await web.post(path + "/drive-files", data={**data, "_csrf": "invalid"})).status_code == 403
        assert (await web.post(path + "/drive-files", data={**data, "index": "-1"})).status_code == 400
        response = await web.post(path + "/drive-files", data=data)
        assert response.status_code == 200 and "file.txt" in response.text and "Прочитать текст" in response.text
        assert response.headers["Cache-Control"] == "private, no-store"
        document = await web.post(path + "/drive-files", data={**data, "index": "0"})
        assert (
            document.status_code == 200 and "hello" in document.text and "no-store" in document.headers["Cache-Control"]
        )
        response = await web.get(path + "/disk-create")
        soup = BeautifulSoup(response.text, "html.parser")
        inputs = {i["name"]: i["value"] for i in soup.select('[data-disk-create="edit"] input[type="hidden"][name]')}
        assert inputs["connection_id"] == "41:folder"
        preview = await web.post(path + "/disk-create/preview", data={**inputs, "name": "new.txt", "text": "new text"})
        soup = BeautifulSoup(preview.text, "html.parser")
        inputs = {i["name"]: i["value"] for i in soup.select('[data-disk-create="preview"] input[type="hidden"][name]')}
        assert (
            "Google Диск" in preview.text
            and "Яндекс разрешает" not in preview.text
            and inputs["connection_id"] == "41:folder"
        )
        response = await web.post(path + "/disk-create/confirm", data={**inputs, "approved": "yes", "text": "new text"})
        assert response.status_code == 200 and "Файл создан на Google Диске" in response.text
