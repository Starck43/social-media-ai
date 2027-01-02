"""Serialized test_schema: two returns in one editor draft, persisted plan and same-name catalog rows."""

import json
from functools import partial

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from starlette.requests import Request

from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs.dispatcher import _execute_claimed
from app.models import FileCatalogObject
from app.models.managers.job_manager import JobManager
from app.models.managers.workspace_connection_manager import workspace_connections
from app.models.planner.task_run import TaskRun
from app.services.file_workspace.connections import create_yandex_connections
from app.services.knowledge.document_chains import document_chains_page
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_source_eligibility import disk_choices
from app.web import task_folder_picker
from app.web.task_editor import _decode_editor_plan, editor_plan
from tests.jobs.test_p22_t28_disk_folder_db import _patch_disk_transports, _yandex_json
from tests.jobs.test_p23_t06_multi_source_db import _provenance
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _select(request, task_id, choice, draft):
    connection_id = choice["binding"]["resource_id"]
    data = {"access": "list", "key": choice["disk_key"], "task_id": str(task_id), "draft": draft}

    async def send(action, **extra):
        response = await task_folder_picker.picker(request, connection_id, dict(data, action=action, **extra))
        assert response.status_code == 200
        return json.loads(response.body)

    view = await send("open")
    data.update(scope=view["scope"], browser=view["csrf"], draft=view["draft"])
    current = (await send("list", offset="0"))["current"]
    assert current["list_allowed"] and not current["read_allowed"]
    result = await send("return", choices=json.dumps([current["choice"]]))
    assert result["refs"] == [current["ref"]]
    return view["draft"]


async def test_same_leaf_in_separate_yandex_roots(workspace, monkeypatch):
    require_isolated_schema()
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    seen = []
    roots = ["/first", "/second"]

    def listing(request):
        assert request.method == "GET" and request.url.path == "/v1/disk/resources"
        root = request.url.params["path"].removeprefix("disk:")
        assert root in roots
        seen.append(root)
        return httpx.Response(200, json=_yandex_json(root, ("act_INV-2026-014_v1.txt",)))

    tenant = workspace.tenants[0].id
    actor = workspace.user.id
    identity = (tenant, actor, "owner")
    request = Request(
        {"type": "http", "session": {}, "query_string": b"", "state": {"web_user": workspace.user, "tenant_id": tenant}}
    )
    async with _patch_disk_transports(monkeypatch, yandex_handler=listing) as client:
        # The browser picker and the queued worker must both stay on the mock transport.
        monkeypatch.setattr(
            task_folder_picker, "list_folder_choices", partial(task_folder_picker.list_folder_choices, client=client)
        )
        with workspace.scope():
            mounts = await create_yandex_connections(
                tenant_id=tenant,
                actor_id=actor,
                folders=[(root, "list") for root in roots],
                oauth_token="synthetic",
                disk_grant=None,
            )
            task = await task_service.create(CreateTask(title="Two synthetic roots"))
            async with async_session_maker() as session:
                choices, limited = await disk_choices(session, identity)
                assert not limited and len(choices) == 2
                assert [item["binding"]["resource_id"] for item in choices] == [m["id"] for m in mounts]
                assert not (await disk_choices(session, (tenant, workspace.other_user.id, "viewer")))[0]
            keys = [item["disk_key"] for item in choices]
            draft = await _select(request, task.id, choices[0], "")
            form = dict(task_type="documents", disk_key=keys, disk_limit="3", disk_draft=draft)
            async with async_session_maker() as session:
                with pytest.raises(ValueError, match="disk_confirmation_required"):
                    await editor_plan(session, identity, form, task_id=task.id, browser_session=request.session)
            assert seen == roots[:1]
            assert await _select(request, task.id, choices[1], draft) == draft
            async with async_session_maker() as session:
                plan, _ = await editor_plan(session, identity, form, task_id=task.id, browser_session=request.session)
            ref = await execution_plan_service.publish(task.id, task.version, json.dumps(plan), require_runnable=True)
            async with async_session_maker() as session:
                persisted = await task_service._task(session, task.id, identity)
                reopened = _decode_editor_plan(await execution_plan_service._revision(session, persisted))
                assert reopened["disk_key"] == keys
            run = await task_run_service.admit_manual(
                task.id, expected_revision=ref.revision, request_key="two-drive-roots"
            )
        with workspace.scope(1):
            async with async_session_maker() as session:
                assert not (await disk_choices(session, (workspace.tenants[1].id, actor, "owner")))[0]
        assert seen == roots
        job = await JobManager.claim_job(run.job_id)
        assert job is not None and (await _execute_claimed(job))["status"] == "done"
        assert seen == roots * 2
        with workspace.scope():
            receipt = await task_run_service.get_receipt(run.run_id)
            assert receipt.status == "done" and receipt.task_id == task.id
            async with async_session_maker() as session:
                stored = await session.get(TaskRun, run.run_id)
                coverage = stored.result["steps"]["list_files"]["sources"]
                assert [(s["provider"], s["connection_id"], s["folder"], s["admitted"]) for s in coverage] == [
                    ("yandex_disk", m["id"], m["root"], 1) for m in mounts
                ]
                rows = (await session.scalars(select(FileCatalogObject).filter_by(tenant_id=tenant))).all()
                assert len(rows) == 2
                assert {(row.connection_id, row.path) for row in rows} == {
                    (m["id"], "disk:" + m["root"] + "/act_INV-2026-014_v1.txt") for m in mounts
                }
                assert "act_INV-2026-014_v1.txt" not in json.dumps(stored.result)

                catalog = {row.connection_id: row.id for row in rows}
            proof = await _provenance(workspace, run)
            sources = {source["binding"]: source["connection_id"] for source in proof["sources"]}
            assert {sources[f["binding"]]: f["object_id"] for f in proof["files"]} == catalog

            async def visible():
                # Refresh the actual Documents view model, not the raw worker result.
                page = await document_chains_page()
                return sorted(
                    (i["provider"], i["connection_id"], i["run_id"]) for chain in page["items"] for i in chain["items"]
                )

            expected = [("yandex_disk", m["id"], run.run_id) for m in mounts]
            assert await visible() == expected
            assert await visible() == expected
            await workspace_connections.disable(tenant_id=tenant, actor_id=actor, connection_id=mounts[0]["id"])
            assert await visible() == expected[1:]
            assert seen == roots * 2
