"""Multi-input receipts and interrupted catalog paging on isolated PostgreSQL."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy import event, func, select, text, update

from app.core.database import async_session_maker
from app.core.pii import decrypt_pii
from app.integrations.email.imap_sync import ImapSyncError
from app.integrations.file_workspace import mailru_webdav
from app.jobs.dispatcher import _execute_claimed
from app.models import FileCatalogObject, FileCatalogObservation, Job, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers import file_catalog_manager
from app.models.managers.job_manager import JobManager
from app.models.planner.task_run import TaskRun
from app.services import task_run_operations
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.utils.crypto import encrypt_secret
from tests.jobs.test_p22_t03_execution_plan_db import _connection
from tests.jobs.test_p22_t10_store_groups_db import _second_mailbox, _two_mailbox_plan
from tests.jobs.test_p22_t28_disk_folder_db import (
    _disk_connection,
    _disk_plan_payload,
    _FakeResponse,
    _mailru_xml,
    _patch_disk_transports,
    _yandex_json,
)

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _admit(workspace, plan):
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic multi-source task"))
        ref = await execution_plan_service.publish(task.id, task.version, json.dumps(plan))
        return await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="one")


async def _dispatch(receipt):
    job = await JobManager.claim_job(receipt.job_id)
    assert job is not None
    return (await _execute_claimed(job))["status"]


async def _provenance(workspace, receipt):
    with workspace.scope():
        assert "provenance" not in await task_run_service.results(receipt.run_id)
        result = await task_run_service.results(receipt.run_id, include_provenance=True)
        return result["provenance"]


async def _mail(workspace, monkeypatch, *, error=None):
    first, second = await _connection(workspace), await _second_mailbox(workspace)
    plan = _two_mailbox_plan(*first, *second)
    plan["steps"].pop()  # The group itself is the result, no Messages sink required.
    async with async_session_maker() as session, session.begin():
        await session.execute(
            update(WorkspaceConnectionSecret)
            .where(WorkspaceConnectionSecret.connection_id.in_([first[0], second[0]]))
            .values(secret_encrypted=encrypt_secret("synthetic"))
        )
    calls = []

    def connect(provider, login, password):
        assert password == "synthetic"
        assert login in {"synthetic@example.invalid", "second@example.invalid"}
        calls.append(provider)
        if provider == "mailru_mail" and error and error != "noperm":
            raise ImapSyncError(error)
        client = MagicMock()
        client.select.return_value = "OK", []
        client.untagged_responses = {"UIDVALIDITY": [b"42"]}

        def uid(command, arg, *args):
            client.select.assert_called_once_with('"INBOX"', readonly=True)
            if command == "SEARCH":
                if error == "noperm" and provider == "mailru_mail":
                    return "NO", [b"[NOPERM] synthetic refusal"]
                return "OK", [b"1 2"]
            assert command == "FETCH" and "BODY.PEEK[HEADER.FIELDS" in args[0]
            header = b"From: Test <private@example.invalid>\r\nSubject: secret subject\r\nMessage-ID: <same>\r\n"
            return "OK", [(f"1 (UID {value})".encode(), header) for value in arg.split(",")]

        client.uid.side_effect = uid
        return client

    monkeypatch.setattr(task_run_operations, "_open_pinned_imap_client", connect)
    return plan, calls


async def test_mail_identity_overlap_and_revoked_viewer(workspace, monkeypatch):
    plan, calls = await _mail(workspace, monkeypatch)
    read, other, group = plan["steps"]
    plan["steps"].insert(2, {**read, "name": "again", "max_items": 1})
    group["inputs"]["mail"].append("again")
    receipt = await _admit(workspace, plan)
    assert await _dispatch(receipt) == "done"
    with workspace.scope():
        replay = await task_run_service.admit_manual(
            receipt.task_id, expected_revision=receipt.revision, request_key="one"
        )
        assert replay.replayed and replay.run_id == receipt.run_id and replay.job_id == receipt.job_id
        assert replay.result["steps"]["group"] == {"status": "done", "count": 2}
        assert replay.result["coverage"] == "partial"
    assert calls == ["mailru_mail", "yandex_mail", "mailru_mail"]
    evidence = await _provenance(workspace, receipt)
    assert (evidence["task_id"], evidence["revision"], evidence["run_id"]) == (
        receipt.task_id,
        receipt.revision,
        receipt.run_id,
    )
    assert [(s["step"], s["count"], s["truncated"]) for s in evidence["sources"]] == [
        ("read1", 2, False),
        ("read2", 2, False),
        ("again", 1, True),
    ]
    assert len(evidence["groups"]) == 2
    records = [record for group in evidence["groups"] for record in group["records"]]
    assert sorted((r["uidvalidity"], r["uid"], len(r["origins"])) for r in records) == [
        (42, 1, 1),
        (42, 1, 1),
        (42, 2, 1),
        (42, 2, 2),
    ]
    assert next(r for r in records if len(r["origins"]) == 2)["origins"] == [
        {"step": "read1", "binding": "inbox"},
        {"step": "again", "binding": "inbox"},
    ]
    async with async_session_maker() as session, session.begin():
        run = await session.get(TaskRun, receipt.run_id)
        assert run.checkpoint_encrypted is None
        assert all(token not in json.dumps(run.result) for token in ("secret subject", "private@", "uidvalidity"))
        assert (await session.get(Job, receipt.job_id)).llm_cost in (None, 0)
        for binding in plan["bindings"]:
            await session.execute(
                update(WorkspaceConnection)
                .where(WorkspaceConnection.id == binding["resource_id"])
                .values(config={"imap_folders": ["Archive"]})
            )
    hidden = await _provenance(workspace, receipt)
    assert hidden["sources"] == hidden["groups"] == []


@pytest.mark.parametrize(
    ("error", "policy", "expected"),
    [
        ("service_unavailable", "continue_partial", "done"),
        ("service_unavailable", "stop", "failed"),
        ("authentication_failed", "continue_partial", "failed"),
        ("noperm", "continue_partial", "failed"),
    ],
)
async def test_missing_mail_producer(workspace, monkeypatch, error, policy, expected):
    plan, calls = await _mail(workspace, monkeypatch, error=error)
    plan["steps"][0]["on_failure"] = policy
    receipt = await _admit(workspace, plan)
    assert await _dispatch(receipt) == expected
    data = await _provenance(workspace, receipt)
    if expected == "done":
        assert calls == ["mailru_mail", "yandex_mail"]
        assert [(s["step"], s["status"]) for s in data["sources"]] == [("read1", "unavailable"), ("read2", "done")]
        assert data["groups"][0]["records"][0]["origins"] == [{"step": "read2", "binding": "inbox2"}]
    else:
        assert calls == ["mailru_mail"]
        assert data["groups"] == []


async def test_incompatible_producer_fails_before_admission(workspace, monkeypatch):
    plan, calls = await _mail(workspace, monkeypatch)
    plan["steps"][1] = {"name": "read2", "operation": "messages.read_connected"}
    plan["bindings"].pop()
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Mixed ports"))
        with pytest.raises(ExecutionPlanError, match="invalid_execution_plan"):
            await execution_plan_service.publish(task.id, task.version, json.dumps(plan))
        assert await execution_plan_service.get_reference(task.id) is None
    assert calls == []


async def _disk(workspace, monkeypatch, *, limit=150, status=200, mutation=None):
    cid, pin = await _disk_connection(workspace, provider="yandex_disk")
    plan = _disk_plan_payload(
        [
            {
                "name": name,
                "capability": "yandex_disk.folders.list",
                "resource_id": cid,
                "path": f"/work/{name}",
                "workspace_account": pin,
            }
            for name in ("first", "second")
        ],
        max_items=limit,
    )
    plan["steps"][0]["on_failure"] = "continue_partial"
    calls = []

    def handler(request):
        assert request.method == "GET" and request.url.path == "/v1/disk/resources"
        folder = request.url.params["path"].removeprefix("disk:")
        offset = int(request.url.params["offset"])
        calls.append((folder, offset))
        assert folder in ("/work/first", "/work/second")
        if folder == "/work/second" and status != 200:
            return httpx.Response(status)
        size = int(request.url.params["limit"])
        assert 1 <= size <= 100
        total = 1 if folder == "/work/first" else (201 if mutation == "long" else 101)
        listing = [f"file-{i:03d}" for i in range(total)]
        if folder == "/work/second" and len(calls) > 3:
            if mutation == "deleted" or (mutation == "boundary_deleted" and len(calls) > 4):
                # Deletion before or immediately after prefix verification shifts file-100 to index 99.
                listing.pop(0)
            elif mutation == "boundary_missing" and len(calls) > 4:
                listing = []
            elif mutation == "reordered":
                listing.reverse()
        names = tuple(listing[offset : offset + size])
        return httpx.Response(200, json=_yandex_json(folder, names, offset=offset))

    receipt = await _admit(workspace, plan)
    client = _patch_disk_transports(monkeypatch, yandex_handler=handler)
    return cid, receipt, calls, client


@pytest.mark.parametrize(
    "recovery",
    ["resume", "revoked", "uncertain", "deleted", "reordered", "quota", "boundary_deleted", "boundary_missing"],
)
async def test_catalog_page_rollback_and_resume(workspace, monkeypatch, recovery):
    cid, receipt, calls, client = await _disk(workspace, monkeypatch, mutation=recovery)

    def interrupt(_mapper, connection, row):
        if row.connection_id == cid and row.name == "file-100":
            connection.execute(text("DO $$ BEGIN RAISE EXCEPTION 'interruption' USING ERRCODE = '40001'; END $$"))

    try:
        event.listen(FileCatalogObject, "after_insert", interrupt)
        try:
            assert await _dispatch(receipt) == "pending"
        finally:
            event.remove(FileCatalogObject, "after_insert", interrupt)
        assert calls == [("/work/first", 0), ("/work/second", 0), ("/work/second", 100)]
        async with async_session_maker() as session, session.begin():
            run = await session.get(TaskRun, receipt.run_id)
            assert json.loads(decrypt_pii(run.checkpoint_encrypted))["$disk"]["offset"] == 100
            assert "offset" not in json.dumps(run.result)
            assert (
                await session.scalar(
                    select(func.count(FileCatalogObject.id)).where(FileCatalogObject.connection_id == cid)
                )
                == 101
            )
            prefix = dict(
                (
                    await session.execute(
                        select(FileCatalogObject.id, FileCatalogObject.observed_at).where(
                            FileCatalogObject.connection_id == cid
                        )
                    )
                ).all()
            )
            job = await session.get(Job, receipt.job_id)
            job.run_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            if recovery == "revoked":
                (await session.get(WorkspaceConnection, cid)).is_active = False
            elif recovery == "uncertain":
                run.checkpoint_encrypted = None
            elif recovery == "quota":
                monkeypatch.setattr(file_catalog_manager, "MAX_OBJECTS", 101)
        assert await _dispatch(receipt) == ("done" if recovery in {"resume", "quota"} else "failed")
        data = await _provenance(workspace, receipt)
        async with async_session_maker() as session:
            run = await session.get(TaskRun, receipt.run_id)
            assert run.checkpoint_encrypted is None
            assert (await session.get(Job, receipt.job_id)).llm_cost in (None, 0)
            # Prefix verification is read-only, including observation timestamps.
            assert prefix == dict(
                (
                    await session.execute(
                        select(FileCatalogObject.id, FileCatalogObject.observed_at).where(
                            FileCatalogObject.id.in_(prefix)
                        )
                    )
                ).all()
            )
            if recovery not in {"resume", "quota"}:
                if recovery in {"boundary_deleted", "boundary_missing"}:
                    assert calls[3:] == [("/work/second", 0), ("/work/second", 99)]
                    assert len(data["files"]) == 101
                elif recovery in {"deleted", "reordered"}:
                    assert calls[3:] == [("/work/second", 0)]
                    assert len(data["files"]) == 101
                else:
                    assert len(calls) == 3
                if recovery == "revoked":
                    assert data["sources"] == data["files"] == []
                else:
                    assert run.result["code"] == "task_step_outcome_requires_review"
                return
            assert calls[3:] == [("/work/second", 0), ("/work/second", 99)]
            if recovery == "quota":
                assert run.result["coverage"] == "partial"
                assert run.result["steps"]["list_disk"]["sources"][1]["error"] == "catalog_quota"
                assert len(data["files"]) == 101
                return
            assert run.result["coverage"] == "complete"
            observed = (
                await session.execute(
                    select(FileCatalogObservation.object_id, FileCatalogObservation.number).where(
                        FileCatalogObservation.tenant_id == workspace.tenants[0].id
                    )
                )
            ).all()
        assert [(s["binding"], s["pages"], s["count"]) for s in data["sources"]] == [
            ("first", 1, 1),
            ("second", 2, 101),
        ]
        assert len(observed) == len(data["files"]) == 102
        assert set(observed) == {(f["object_id"], f["observation"]) for f in data["files"]}
        assert all(key not in json.dumps(data) for key in ("offset", "file-", "token", "/work"))
        async with async_session_maker() as session, session.begin():
            account = await session.get(WorkspaceConnection, cid)
            account.config = {
                "file_policy": {
                    "version": 1,
                    "root": "disk:/work",
                    "restrictions": [{"path": "disk:/work/second/file-001", "deny": ["list"]}],
                }
            }
        hidden = await _provenance(workspace, receipt)
        assert hidden["sources"] == hidden["files"] == []
    finally:
        await client.aclose()


@pytest.mark.parametrize("case", ["quota", "bounded", "denied"])
async def test_disk_partial_limit_and_authorization(workspace, monkeypatch, case):
    limit = 2 if case == "bounded" else 150
    cid, receipt, calls, client = await _disk(
        workspace, monkeypatch, limit=limit, status=401 if case == "denied" else 200
    )
    if case == "quota":
        monkeypatch.setattr(file_catalog_manager, "MAX_OBJECTS", 101)
    try:
        assert await _dispatch(receipt) == ("failed" if case == "denied" else "done")
        async with async_session_maker() as session:
            run = await session.get(TaskRun, receipt.run_id)
            step = run.result["steps"]["list_disk"]
            assert run.checkpoint_encrypted is None
            assert "offset" not in json.dumps(run.result)
            if case == "denied":
                assert step["error"] == "reauthorization_required"
                assert len(calls) == 2
                return
            assert run.result["coverage"] == "partial"
            failed = step["sources"][1]
            assert failed["truncated"] is True
            if case == "quota":
                assert failed["error"] == "catalog_quota" and failed["pages"] == 1
                assert len(calls) == 3
            else:
                assert failed["status"] == "done" and len(calls) == 2
            assert await session.scalar(
                select(func.count(FileCatalogObject.id)).where(FileCatalogObject.connection_id == cid)
            ) == (101 if case == "quota" else 3)
        data = await _provenance(workspace, receipt)
        assert len(data["files"]) == (101 if case == "quota" else 3)
        assert data["sources"][1]["truncated"] is True
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    ("child", "propstat", "code"),
    [
        (False, False, 401),
        (False, True, 403),
        (True, False, 403),
        (True, True, 401),
    ],
)
async def test_webdav_multistatus_denial_stops_partial_plan(workspace, monkeypatch, child, propstat, code):
    cid, pin = await _disk_connection(workspace, provider="mailru_cloud")
    plan = _disk_plan_payload(
        [
            {
                "name": name,
                "capability": "mailru_cloud.folders.list",
                "resource_id": cid,
                "path": f"/work/{name}",
                "workspace_account": pin,
            }
            for name in ("first", "second", "last")
        ]
    )
    plan["steps"][0]["on_failure"] = "continue_partial"
    calls = []

    async def request_once(_protocol, request, _opener, _limit, *, success_status):
        assert success_status == 207 and request.startswith(b"PROPFIND ")
        path = request.split(b" ", 2)[1].decode()
        calls.append(path)
        if path != "/work/second/":
            return _FakeResponse(207, _mailru_xml(path, ("allowed",)))
        target = path + "private" if child else path
        status = f"<status>HTTP/1.1 {code} denied</status>"
        if propstat:
            status = f"<propstat><prop><resourcetype/></prop>{status}</propstat>"
        root = (
            f"<response><href>{path}</href><propstat><prop><resourcetype><collection/></resourcetype></prop>"
            "<status>HTTP/1.1 200 OK</status></propstat></response>"
            if child
            else ""
        )
        body = f'<multistatus xmlns="DAV:">{root}<response><href>{target}</href>{status}</response></multistatus>'
        return _FakeResponse(207, body.encode())

    monkeypatch.setattr(mailru_webdav, "_request_once", request_once)
    receipt = await _admit(workspace, plan)
    assert await _dispatch(receipt) == "failed"
    assert calls == ["/work/first/", "/work/second/"]
    async with async_session_maker() as session:
        run = await session.get(TaskRun, receipt.run_id)
        step = run.result["steps"]["list_disk"]
        assert step["error"] == "reauthorization_required" and step["authorization"] is True
        assert [(s["status"], s["admitted"]) for s in step["sources"]] == [("done", 1), ("unavailable", 0)]
        assert "private" not in json.dumps(run.result)
        assert (
            await session.scalars(select(FileCatalogObject.name).where(FileCatalogObject.connection_id == cid))
        ).all() == ["allowed"]


async def test_repeated_interruption_after_overlapping_page(workspace, monkeypatch):
    cid, receipt, calls, client = await _disk(workspace, monkeypatch, limit=250, mutation="long")
    try:
        for start in (100, 199):

            def interrupt(_mapper, connection, row):
                if row.connection_id == cid and row.name == f"file-{start}":
                    connection.execute(text("DO $$ BEGIN RAISE EXCEPTION 'rollback' USING ERRCODE = '40001'; END $$"))

            event.listen(FileCatalogObject, "after_insert", interrupt)
            try:
                assert await _dispatch(receipt) == "pending"
            finally:
                event.remove(FileCatalogObject, "after_insert", interrupt)
            async with async_session_maker() as session, session.begin():
                run = await session.get(TaskRun, receipt.run_id)
                assert json.loads(decrypt_pii(run.checkpoint_encrypted))["$disk"]["offset"] == start
                job = await session.get(Job, receipt.job_id)
                job.run_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        assert await _dispatch(receipt) == "done"
        data = await _provenance(workspace, receipt)
        assert [(s["binding"], s["pages"], s["count"]) for s in data["sources"]] == [
            ("first", 1, 1),
            ("second", 3, 201),
        ]
        assert len(data["files"]) == len({item["object_id"] for item in data["files"]}) == 202
        assert [offset for folder, offset in calls if folder == "/work/second"] == [0, 100, 0, 99, 198, 0, 100, 198]
    finally:
        await client.aclose()
