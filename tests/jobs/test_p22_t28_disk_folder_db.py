"""Real PostgreSQL acceptance tests for P22-T28 disk.list_folder tasks (no live provider I/O)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete, func, select, text, update

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.file_workspace import mailru_webdav
from app.integrations.task_resources import WorkspaceAccountPin
from app.jobs.dispatcher import _execute_claimed
from app.models import FileCatalogObject, FileCatalogObservation
from app.models.integrations.connection import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers import file_catalog_manager
from app.models.managers.job_manager import JobManager
from app.models.planner.execution_plan import TaskPlanBinding
from app.models.planner.task_run import TaskRun
from app.services import task_run_disk
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_parameters import ParameterError, parse_step_parameters
from app.services.task_run_admission import task_run_service
from app.services.task_run_triggers import task_trigger_service
from app.utils.crypto import encrypt_secret
from tests.jobs.test_p22_t03_execution_plan_db import _connection as _mail_connection
from tests.shared.execution_plan_payloads import mail_plan
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@dataclass(frozen=True)
class _FakeResponse:
    status_code: int
    _body: bytes


def _yandex_json(folder: str, names: tuple[str, ...], *, offset: int = 0) -> dict:
    base = "disk:" + folder.rstrip("/")
    return {
        "path": base,
        "type": "dir",
        "_embedded": {
            "offset": offset,
            "items": [{"path": f"{base}/{name}", "name": name, "type": "file"} for name in names],
        },
    }


def _mailru_xml(folder: str, names: tuple[str, ...]) -> bytes:
    base = folder.rstrip("/")
    rows = [
        f"<response><href>{base}/</href><propstat><prop><resourcetype><collection/></resourcetype></prop>"
        f"<status>HTTP/1.1 200 OK</status></propstat></response>"
    ]
    for name in names:
        rows.append(
            f"<response><href>{base}/{name}</href><propstat><prop><resourcetype/></prop>"
            f"<status>HTTP/1.1 200 OK</status></propstat></response>"
        )
    return ('<multistatus xmlns="DAV:">' + "".join(rows) + "</multistatus>").encode("utf-8")


async def _disk_connection(
    workspace,
    *,
    provider: str,
    root: str = "disk:/work",
    restrictions: list[dict] | None = None,
    state: str = "verified",
    is_active: bool = True,
    with_secret: bool = True,
) -> tuple[int, str]:
    auth_method = "oauth_token" if provider == "yandex_disk" else "webdav_password"
    secret_raw = "synthetic-yandex-token" if provider == "yandex_disk" else json.dumps(["user@mail.ru", "app-pass"])
    async with async_session_maker() as session, session.begin():
        conn = WorkspaceConnection(
            tenant_id=workspace.tenants[0].id,
            owner_user_id=workspace.user.id,
            platform=provider,
            provider_id=provider,
            auth_method=auth_method,
            schema_version=CATALOG_VERSION,
            label=f"Synthetic {provider}",
            account_key=f"{provider}-{uuid4().hex[:8]}@example.invalid",
            config={"file_policy": {"version": 1, "root": root, "restrictions": list(restrictions or [])}},
            is_active=is_active,
            state=state,
        )
        session.add(conn)
        await session.flush()
        if with_secret:
            session.add(WorkspaceConnectionSecret(connection_id=conn.id, secret_encrypted=encrypt_secret(secret_raw)))
        return conn.id, WorkspaceAccountPin.from_connection(conn).digest


def _disk_plan_payload(bindings: list[dict], *, max_items: int = 50, scheduled: bool = False) -> dict:
    trigger = {"type": "schedule", "cron": "* * * * *", "timezone": "UTC"} if scheduled else {"type": "once"}
    return {
        "version": 1,
        "trigger": trigger,
        "bindings": bindings,
        "steps": [
            {
                "name": "list_disk",
                "operation": "disk.list_folder",
                "bindings": [item["name"] for item in bindings],
                "parameters": {"max_items": max_items},
            }
        ],
    }


def _patch_disk_transports(
    monkeypatch, *, yandex_handler, mailru_xml_bytes: bytes | None = None, mailru_status: int = 207
):
    client = httpx.AsyncClient(transport=httpx.MockTransport(yandex_handler))
    monkeypatch.setattr(
        task_run_disk,
        "DISK_PROVIDER_FACTORIES",
        {
            "yandex_disk": lambda: task_run_disk.DiskProviderClient("yandex_disk", client),
            "mailru_cloud": task_run_disk._build_mailru_cloud_client,
        },
    )

    async def fake_request_once(*_args, **_kwargs):
        return _FakeResponse(status_code=mailru_status, _body=mailru_xml_bytes or b"")

    monkeypatch.setattr(mailru_webdav, "_request_once", fake_request_once)
    return client


async def test_publish_and_run_yandex_and_mailru_disk_folders_and_idempotent_replay(workspace, monkeypatch):
    require_isolated_schema()
    y_id, y_pin = await _disk_connection(workspace, provider="yandex_disk", root="disk:/work")
    m_id, m_pin = await _disk_connection(workspace, provider="mailru_cloud", root="disk:/docs")
    payload = _disk_plan_payload(
        [
            {
                "name": "yandex_work",
                "capability": "yandex_disk.folders.list",
                "resource_id": y_id,
                "path": "/work",
                "workspace_account": y_pin,
            },
            {
                "name": "mailru_docs",
                "capability": "mailru_cloud.folders.list",
                "resource_id": m_id,
                "path": "/docs",
                "workspace_account": m_pin,
            },
        ],
        max_items=50,
    )

    with workspace.scope():
        task = await task_service.create(CreateTask(title="Cloud folders sync"))
        ref = await execution_plan_service.publish(task.id, task.version, json.dumps(payload))

    async with async_session_maker() as session:
        rows = (
            await session.scalars(
                select(TaskPlanBinding)
                .where(TaskPlanBinding.tenant_id == workspace.tenants[0].id, TaskPlanBinding.task_id == task.id)
                .order_by(TaskPlanBinding.name)
            )
        ).all()
        assert [(r.kind, r.source_id, r.connection_id) for r in rows] == [
            ("disk_folder", None, m_id),
            ("disk_folder", None, y_id),
        ]

    client = _patch_disk_transports(
        monkeypatch,
        yandex_handler=lambda _req: httpx.Response(200, json=_yandex_json("/work", ("report.pdf", "notes.txt"))),
        mailru_xml_bytes=_mailru_xml("/docs", ("budget.xlsx",)),
    )
    try:
        with workspace.scope():
            first = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="run-1")
        job1 = await JobManager.claim_job(first.job_id)
        assert job1 is not None
        outcome1 = await _execute_claimed(job1)
        assert outcome1["status"] == "done" and outcome1["result"] == {"status": "done", "coverage": "complete"}

        async with async_session_maker() as session:
            run1 = await session.get(TaskRun, first.run_id)
            sources1 = run1.result["steps"]["list_disk"]["sources"]
            assert [(s["provider"], s["admitted"], s["pages"], s["truncated"], s["status"]) for s in sources1] == [
                ("yandex_disk", 2, 1, False, "done"),
                ("mailru_cloud", 1, 1, False, "done"),
            ]
            obs_after_first = await session.scalar(
                select(func.count())
                .select_from(FileCatalogObservation)
                .where(FileCatalogObservation.tenant_id == workspace.tenants[0].id)
            )
            obj_after_first = await session.scalar(
                select(func.count())
                .select_from(FileCatalogObject)
                .where(FileCatalogObject.tenant_id == workspace.tenants[0].id)
            )
            assert obj_after_first == 3 and obs_after_first == 3

        with workspace.scope():
            second = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="run-2")
        job2 = await JobManager.claim_job(second.job_id)
        assert job2 is not None
        outcome2 = await _execute_claimed(job2)
        assert outcome2["status"] == "done" and outcome2["result"] == {"status": "done", "coverage": "complete"}

        async with async_session_maker() as session:
            run2 = await session.get(TaskRun, second.run_id)
            sources2 = run2.result["steps"]["list_disk"]["sources"]
            assert [(s["created"], s["metadata_changed"], s["admitted"]) for s in sources2] == [(0, 0, 2), (0, 0, 1)]
            obs_after_second = await session.scalar(
                select(func.count())
                .select_from(FileCatalogObservation)
                .where(FileCatalogObservation.tenant_id == workspace.tenants[0].id)
            )
            assert obs_after_second == 3
    finally:
        await client.aclose()


async def test_zero_object_folder_and_scheduled_run_both_succeed(workspace, monkeypatch):
    require_isolated_schema()
    y_id, y_pin = await _disk_connection(workspace, provider="yandex_disk", root="disk:/work")
    payload = _disk_plan_payload(
        [
            {
                "name": "empty_dir",
                "capability": "yandex_disk.folders.list",
                "resource_id": y_id,
                "path": "/work",
                "workspace_account": y_pin,
            }
        ],
        max_items=25,
        scheduled=True,
    )
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Scheduled empty folder"))
        ref = await execution_plan_service.publish(task.id, task.version, json.dumps(payload))
        trigger = await task_trigger_service.configure(
            task.id, revision=ref.revision, expected_version=ref.task_version, enabled=True
        )

    client = _patch_disk_transports(
        monkeypatch,
        yandex_handler=lambda _req: httpx.Response(200, json=_yandex_json("/work", ())),
    )
    try:
        with tenant_scope(workspace.tenants[0].id):
            stats = await task_trigger_service.tick(workspace.tenants[0].id, trigger.next_due_at)
        assert stats == {"due": 1, "enqueued": 1, "failed": 0}
        async with async_session_maker() as session:
            run = await session.scalar(select(TaskRun).where(TaskRun.task_id == task.id))
            assert run is not None and run.job_id is not None
        job = await JobManager.claim_job(run.job_id, now=trigger.next_due_at)
        assert job is not None
        outcome = await _execute_claimed(job)
        assert outcome["status"] == "done" and outcome["result"] == {"status": "done", "coverage": "complete"}
        async with async_session_maker() as session:
            finished = await session.get(TaskRun, run.id)
            src = finished.result["steps"]["list_disk"]["sources"][0]
            assert src["status"] == "done" and src["admitted"] == 0 and src["pages"] == 1 and src["truncated"] is False
            assert "error" not in src
    finally:
        await client.aclose()


async def test_disk_folder_publication_refusals_leave_no_partial_revision(workspace):
    require_isolated_schema()
    y_id, y_pin = await _disk_connection(
        workspace,
        provider="yandex_disk",
        root="disk:/work",
        restrictions=[{"path": "disk:/work/private", "deny": ["list"]}],
    )
    revoked_id, revoked_pin = await _disk_connection(
        workspace, provider="yandex_disk", root="disk:/work", is_active=False
    )

    cases = [
        ("/outside", y_id, y_pin, 10, "resource_unavailable"),
        ("/work/private", y_id, y_pin, 10, "resource_unavailable"),
        ("/work", revoked_id, revoked_pin, 10, "resource_unavailable"),
        (None, y_id, y_pin, 10, "select_resource"),
        ("/work", y_id, y_pin, 0, "invalid_execution_plan"),
        ("/work", y_id, y_pin, 5000, "invalid_execution_plan"),
    ]
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Refused disk task"))
        for folder, conn_id, pin, limit, expected in cases:
            payload = _disk_plan_payload(
                [
                    {
                        "name": "folder",
                        "capability": "yandex_disk.folders.list",
                        "resource_id": conn_id,
                        "path": folder,
                        "workspace_account": pin,
                    }
                ],
                max_items=limit,
            )
            with pytest.raises(ExecutionPlanError, match=f"^{expected}$"):
                await execution_plan_service.publish(task.id, task.version, json.dumps(payload))
        for bad_limit in (0, 5000):
            with pytest.raises(ParameterError, match="^invalid_step_parameters$") as param_exc:
                parse_step_parameters("disk.list_folder", {"max_items": bad_limit})
            assert param_exc.value.field == "max_items"
        assert await execution_plan_service.get_reference(task.id) is None


async def test_catalog_quota_and_revoked_connection_stop_worker_cleanly(workspace, monkeypatch):
    require_isolated_schema()
    y_id, y_pin = await _disk_connection(workspace, provider="yandex_disk", root="disk:/work")
    payload = _disk_plan_payload(
        [
            {
                "name": "folder",
                "capability": "yandex_disk.folders.list",
                "resource_id": y_id,
                "path": "/work",
                "workspace_account": y_pin,
            }
        ],
        max_items=20,
    )
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Quota and revoke test"))
        ref = await execution_plan_service.publish(task.id, task.version, json.dumps(payload))
        quota_receipt = await task_run_service.admit_manual(
            task.id, expected_revision=ref.revision, request_key="quota-1"
        )

    monkeypatch.setattr(file_catalog_manager, "MAX_OBJECTS", 1)
    client = _patch_disk_transports(
        monkeypatch,
        yandex_handler=lambda _req: httpx.Response(200, json=_yandex_json("/work", ("a.txt", "b.txt"))),
    )
    try:
        job = await JobManager.claim_job(quota_receipt.job_id)
        assert job is not None
        outcome = await _execute_claimed(job)
        assert outcome["status"] == "failed"
        async with async_session_maker() as session:
            run = await session.get(TaskRun, quota_receipt.run_id)
            step_result = run.result["steps"]["list_disk"]
            assert step_result["status"] == "unavailable" and step_result["error"] == "catalog_quota"
            assert step_result["sources"] == [
                {
                    "connection_id": y_id,
                    "provider": "yandex_disk",
                    "folder": "/work",
                    "status": "unavailable",
                    "error": "catalog_quota",
                    "admitted": 0,
                    "created": 0,
                    "metadata_changed": 0,
                    "pages": 0,
                    "truncated": False,
                }
            ]

        with workspace.scope():
            revoke_receipt = await task_run_service.admit_manual(
                task.id, expected_revision=ref.revision, request_key="revoke-1"
            )
        async with async_session_maker() as session, session.begin():
            await session.execute(
                update(WorkspaceConnection).where(WorkspaceConnection.id == y_id).values(is_active=False)
            )
        job2 = await JobManager.claim_job(revoke_receipt.job_id)
        assert job2 is not None
        outcome2 = await _execute_claimed(job2)
        assert outcome2["status"] == "failed"
        async with async_session_maker() as session:
            run2 = await session.get(TaskRun, revoke_receipt.run_id)
            assert run2.result["code"] == "resource_unavailable"
    finally:
        await client.aclose()


async def test_existing_mail_plan_publishes_and_loads_unchanged_after_migration(workspace):
    require_isolated_schema()
    mail_id, mail_pin = await _mail_connection(workspace)
    raw = json.dumps(mail_plan(mail_id, mail_pin))
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Mail regression check"))
        ref = await execution_plan_service.publish(task.id, task.version, raw)
        admitted = await execution_plan_service.load_for_admission(task.id, ref.revision)
        assert admitted.resources[0].selection.path == "INBOX"


@pytest.mark.parametrize(
    ("http_status", "expected_error"), [(404, "folder_unavailable"), (401, "reauthorization_required")]
)
async def test_multi_folder_stop_preserves_admitted_and_failed_sources_in_receipt(
    workspace, monkeypatch, http_status, expected_error
):
    require_isolated_schema()
    y_id, y_pin = await _disk_connection(workspace, provider="yandex_disk", root="disk:/work")
    m_id, m_pin = await _disk_connection(workspace, provider="mailru_cloud", root="disk:/docs")
    payload = _disk_plan_payload(
        [
            {
                "name": "yandex_work",
                "capability": "yandex_disk.folders.list",
                "resource_id": y_id,
                "path": "/work",
                "workspace_account": y_pin,
            },
            {
                "name": "mailru_docs",
                "capability": "mailru_cloud.folders.list",
                "resource_id": m_id,
                "path": "/docs",
                "workspace_account": m_pin,
            },
        ],
        max_items=50,
    )
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Multi-folder stop coverage"))
        ref = await execution_plan_service.publish(task.id, task.version, json.dumps(payload))
        receipt = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="stop-cov")

    client = _patch_disk_transports(
        monkeypatch,
        yandex_handler=lambda _req: httpx.Response(200, json=_yandex_json("/work", ("a.txt", "b.txt"))),
        mailru_xml_bytes=b"",
        mailru_status=http_status,
    )
    try:
        job = await JobManager.claim_job(receipt.job_id)
        assert job is not None
        outcome = await _execute_claimed(job)
        assert outcome["status"] == "failed"
        async with async_session_maker() as session:
            run = await session.get(TaskRun, receipt.run_id)
            step_result = run.result["steps"]["list_disk"]
            assert step_result["status"] == "unavailable"
            assert step_result["error"] == expected_error
            assert [
                (s["provider"], s["status"], s["admitted"], s["pages"], s.get("error")) for s in step_result["sources"]
            ] == [
                ("yandex_disk", "done", 2, 1, None),
                ("mailru_cloud", "unavailable", 0, 0, expected_error),
            ]
        from app.services.workspace.task_hub import run_status

        with workspace.scope():
            status = await run_status(task.id, receipt.run_id)
        if http_status == 401:
            assert status["outcome"]["auth_provider"] == "mailru_cloud"
            assert status["outcome"]["auth_url"].endswith("#conn-ws-mailru_cloud")
        else:
            assert "auth_url" not in status["outcome"]
    finally:
        await client.aclose()


async def test_disk_folder_missing_or_revoked_secret_requires_reauthorization(workspace):
    require_isolated_schema()
    no_secret_id, no_secret_pin = await _disk_connection(
        workspace, provider="yandex_disk", root="disk:/work", with_secret=False
    )
    reauth_state_id, reauth_state_pin = await _disk_connection(
        workspace, provider="yandex_disk", root="disk:/work", state="reauth"
    )
    live_id, live_pin = await _disk_connection(workspace, provider="yandex_disk", root="disk:/work")

    with workspace.scope():
        refused_task = await task_service.create(CreateTask(title="Reauth refusal task"))
        for conn_id, pin in ((no_secret_id, no_secret_pin), (reauth_state_id, reauth_state_pin)):
            bad_payload = _disk_plan_payload(
                [
                    {
                        "name": "folder",
                        "capability": "yandex_disk.folders.list",
                        "resource_id": conn_id,
                        "path": "/work",
                        "workspace_account": pin,
                    }
                ],
                max_items=10,
            )
            with pytest.raises(ExecutionPlanError, match="^reauthorization_required$"):
                await execution_plan_service.publish(refused_task.id, refused_task.version, json.dumps(bad_payload))
        assert await execution_plan_service.get_reference(refused_task.id) is None

        live_task = await task_service.create(CreateTask(title="Live disk reauth task"))
        other_id, other_pin = await _disk_connection(workspace, provider="mailru_cloud", root="disk:/docs")
        live_payload = _disk_plan_payload(
            [
                {
                    "name": "unaffected",
                    "capability": "mailru_cloud.folders.list",
                    "resource_id": other_id,
                    "path": "/docs",
                    "workspace_account": other_pin,
                },
                {
                    "name": "folder",
                    "capability": "yandex_disk.folders.list",
                    "resource_id": live_id,
                    "path": "/work",
                    "workspace_account": live_pin,
                },
            ],
            max_items=10,
        )
        ref = await execution_plan_service.publish(live_task.id, live_task.version, json.dumps(live_payload))

    # Delete secret after publish -> admission refuses with reauthorization_required.
    async with async_session_maker() as session, session.begin():
        await session.execute(
            delete(WorkspaceConnectionSecret).where(WorkspaceConnectionSecret.connection_id == live_id)
        )
    with workspace.scope():
        with pytest.raises(ExecutionPlanError, match="^reauthorization_required$") as exc:
            await task_run_service.admit_manual(
                live_task.id, expected_revision=ref.revision, request_key="reauth-admit-1"
            )

        assert exc.value.auth_provider == "yandex_disk"

    # Restore secret, admit a run, then revoke the secret before worker execution -> worker stops cleanly.
    async with async_session_maker() as session, session.begin():
        session.add(
            WorkspaceConnectionSecret(connection_id=live_id, secret_encrypted=encrypt_secret("synthetic-yandex-token"))
        )
    with workspace.scope():
        receipt = await task_run_service.admit_manual(
            live_task.id, expected_revision=ref.revision, request_key="reauth-worker-1"
        )
    async with async_session_maker() as session, session.begin():
        await session.execute(
            delete(WorkspaceConnectionSecret).where(WorkspaceConnectionSecret.connection_id == live_id)
        )
    job = await JobManager.claim_job(receipt.job_id)
    assert job is not None
    outcome = await _execute_claimed(job)
    assert outcome["status"] == "failed"
    async with async_session_maker() as session:
        run = await session.get(TaskRun, receipt.run_id)
        assert run is not None and run.result["code"] == "reauthorization_required"
    with workspace.scope():
        fetched = await task_run_service.get_receipt(receipt.run_id)
        assert fetched.result == {"code": "reauthorization_required"}
        from app.services.workspace.task_hub import run_status

        status = await run_status(live_task.id, receipt.run_id)
        assert status["outcome"]["auth_url"].endswith("#conn-ws-yandex_disk")


async def test_migration_refuses_disk_folder_downgrade_and_succeeds_after_cleanup(workspace):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from app.core.database import engine

    schema = require_isolated_schema()
    y_id, y_pin = await _disk_connection(workspace, provider="yandex_disk", root="disk:/work")
    payload = _disk_plan_payload(
        [
            {
                "name": "folder",
                "capability": "yandex_disk.folders.list",
                "resource_id": y_id,
                "path": "/work",
                "workspace_account": y_pin,
            }
        ],
        max_items=10,
    )
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Migration downgrade guard"))
        await execution_plan_service.publish(task.id, task.version, json.dumps(payload))

    repo_root = Path(__file__).resolve().parents[2]
    config = Config(str(repo_root / "tests/fixtures/historical/alembic.ini"))
    config.set_main_option("script_location", str(repo_root / "migrations"))

    # 1. Downgrade to 0168 must refuse while any disk_folder binding exists.
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        with (
            pytest.raises(Exception, match="Cannot downgrade while disk_folder bindings exist"),
            connection.begin_nested(),
        ):
            command.downgrade(config, "0168")

    async with async_session_maker() as session:
        remaining = await session.scalar(
            select(func.count(TaskPlanBinding.name)).where(
                TaskPlanBinding.tenant_id == workspace.tenants[0].id,
                TaskPlanBinding.kind == "disk_folder",
            )
        )
        assert remaining == 1

    # 2. Run the documented cleanup SQL, complete downgrade to 0168, and upgrade back to head.
    downgraded = False
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    f'DELETE FROM "{schema}".task_plan_revisions r '
                    f'USING "{schema}".task_bindings b '
                    "WHERE b.tenant_id = r.tenant_id AND b.task_id = r.task_id "
                    "AND b.revision = r.revision AND b.kind = 'disk_folder'"
                )
            )
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0168")
            downgraded = True
        with engine.connect() as connection:
            assert connection.scalar(text(f'SELECT version_num FROM "{schema}".alembic_version')) == "0168"
    finally:
        if downgraded:
            with engine.begin() as connection:
                config.attributes["connection"] = connection
                command.upgrade(config, "p22t28_disk_folder_binding")

    with engine.connect() as connection:
        assert (
            connection.scalar(text(f'SELECT version_num FROM "{schema}".alembic_version'))
            == "p22t28_disk_folder_binding"
        )
