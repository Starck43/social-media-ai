"""Registered task editor -> publication -> worker on isolated PostgreSQL. Fixture transports only."""

from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from starlette.datastructures import FormData

from app.core.database import async_session_maker
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.file_workspace import mailru_webdav
from app.jobs.dispatcher import _execute_claimed
from app.main import create_application
from app.models import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.job_manager import JobManager
from app.models.planner.task_run import TaskRun
from app.services import task_run_crm
from app.services.planner.canonical_tasks import task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_source_eligibility import eligible_sources
from app.types import ActionType
from app.utils.crypto import encrypt_secret
from app.web.task_editor import editor_plan, load_editor_task
from tests.jobs.test_p22_t03_execution_plan_db import _connection
from tests.jobs.test_p22_t28_disk_folder_db import _disk_connection, _FakeResponse, _mailru_xml
from tests.shared.web_session import session_cookie

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _portal(workspace, label, *, active=True):
    async with async_session_maker() as session, session.begin():
        row = WorkspaceConnection(
            tenant_id=workspace.tenants[0].id,
            owner_user_id=workspace.user.id,
            platform="bitrix24",
            provider_id="bitrix24",
            auth_method="oauth2",
            schema_version=CATALOG_VERSION,
            label=label,
            account_key=f"{label}.example.invalid",
            config={},
            state="verified",
            is_active=active,
        )
        session.add(row)
        await session.flush()
        session.add(WorkspaceConnectionSecret(connection_id=row.id, secret_encrypted=encrypt_secret("test-only")))
        return row.id


async def _editor(client, workspace):
    client.cookies.set("session", session_cookie(workspace.user, workspace.tenants[0].id), domain="testserver.local")
    page = BeautifulSoup((await client.get("/web/tasks/new")).text, "html.parser")
    return page, page.select_one("[data-task-editor] input[name=_csrf]")["value"]


async def _basic_edit_and_reopen(client, task_id, kind):
    page = BeautifulSoup((await client.get(f"/web/tasks/{task_id}?edit=1")).text, "html.parser")
    form = page.select_one("form#task-edit")
    assert form.select_one("input[name=has_inline_plan]")["value"] == "0"
    link = form.select_one(f'a[href*="/automation?step={kind}"]')
    assert link is not None
    data = {
        key: form.select_one(f"input[name={key}]")["value"] for key in ("_csrf", "expected_version", "has_inline_plan")
    }
    result = await client.post(form["action"], data={**data, "title": "Renamed", "task_type": kind})
    assert result.status_code == 303
    response = await client.get(link["href"])
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser")


async def test_review_two_portals_cloud_metadata_reopen_replay_and_lost_access(workspace, monkeypatch):
    first, second = [await _portal(workspace, name) for name in ("alpha", "beta")]
    await _portal(workspace, "disabled", active=False)
    folder_ids = [
        (await _disk_connection(workspace, provider="mailru_cloud", root=path))[0] for path in ("/contracts", "/other")
    ]
    calls = []

    async def portal(*, connection_id, tenant_id, actor_id, method_name, params, session):
        assert tenant_id == workspace.tenants[0].id and actor_id == workspace.user.id
        assert method_name == "crm.deal.list" and params["start"] == 0 and connection_id in (first, second)
        assert "/contracts" not in str(params) and "/other" not in str(params)
        calls.append(connection_id)
        return {"result": [{"ID": "21"}]}

    async def cloud(protocol, wire, connect, limit, *, success_status):
        assert wire.startswith(b"PROPFIND /") and success_status == 207
        path = wire.split(b" ", 2)[1].decode().rstrip("/")
        assert path in ("/contracts", "/other")
        calls.append(path)
        if path == "/other":
            return _FakeResponse(503, b"")
        return _FakeResponse(207, _mailru_xml(path, ("deal-21.pdf",)))

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", portal)
    monkeypatch.setattr(mailru_webdav, "_request_once", cloud)
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")
    monkeypatch.delenv("CRM_READ_RELEASED", raising=False)
    async with AsyncClient(transport=ASGITransport(app=create_application()), base_url="http://testserver") as client:
        page, csrf = await _editor(client, workspace)
        assert not page.select("[data-crm-task-choice]") and "Битрикс24 отключено" in page.text
        monkeypatch.setenv("CRM_READ_RELEASED", "1")
        page, csrf = await _editor(client, workspace)
        assert not page.select("[name=crm_connection_ids][checked]")
        assert {int(node["value"]) for node in page.select("[name=crm_connection_ids]")} == {first, second}
        assert not page.select("[name=task_type][value=onec]") and "1С недоступна" in page.text
        keys = [page.select_one(f'[name=disk_key][data-connection="{cid}"]')["value"] for cid in folder_ids]
        payload = {
            "_csrf": csrf,
            "title": "Deal review",
            "intent": "publish",
            "task_type": "crm",
            "crm_connection_ids": [str(second), str(first)],
            "crm_select": "selected",
            "crm_entity_kind": "deal",
            "crm_deal_files": "yes",
            "disk_key": keys,
            "disk_limit": "10",
            "crm_dry_run": "yes",
        }
        created = await client.post("/web/tasks/new", data=payload)
        assert created.status_code == 303
        task_id = int(urlsplit(created.headers["location"]).path.split("/")[-1])
        reopened = await _basic_edit_and_reopen(client, task_id, "crm")
        selected = reopened.select("[data-service-selected] input[name=crm_connection_ids][checked]")
        assert [node["value"] for node in selected] == [str(second), str(first)]
        assert [node["value"] for node in reopened.select("[data-disk-selected] input[checked]")] == keys
        assert reopened.select_one("[name=crm_deal_files][checked]") and calls == []

    with workspace.scope():
        ref = await execution_plan_service.get_reference(task_id)
        assert ref.revision == 1
        run = await task_run_service.admit_manual(task_id, expected_revision=ref.revision, request_key="review-1")
    job = await JobManager.claim_job(run.job_id)
    assert job is not None
    outcome = await _execute_claimed(job)
    assert outcome["status"] == "done" and outcome["result"]["coverage"] == "partial"
    assert calls == [second, first, "/contracts", "/other"]
    with workspace.scope():
        replay = await task_run_service.admit_manual(task_id, expected_revision=ref.revision, request_key="review-1")
        assert replay.replayed and replay.run_id == run.run_id
        results = await task_run_service.results(run.run_id, include_provenance=True)
        assert results["crm"]["summary"]["connection_ids"] == [second, first]
        assert results["crm"]["summary"]["written"] == 0 and results["crm"]["summary"]["evidence"] == "fixture"
        provenance = results["provenance"]
        assert (provenance["task_id"], provenance["revision"], provenance["run_id"]) == (task_id, 1, run.run_id)
        assert [(row["connection_id"], row["status"]) for row in provenance["sources"]] == [
            (folder_ids[0], "done"),
            (folder_ids[1], "unavailable"),
        ]
        assert [item["binding"] for item in provenance["files"]] == ["folder"]
        async with async_session_maker() as session, session.begin():
            await session.execute(
                update(WorkspaceConnection)
                .where(WorkspaceConnection.id.in_([second, folder_ids[0]]))
                .values(is_active=False)
            )
        after = await task_run_service.results(run.run_id, include_provenance=True)
        assert after["crm"]["summary"]["connection_ids"] == [first]
        assert not after["provenance"]["files"]
        _, values = await load_editor_task(task_id)
        assert values["disk_missing"] and values["disk_key"] == keys


async def test_editor_rejects_foreign_ports_duplicates_and_unconfirmed_folder(workspace, monkeypatch):
    cid = await _portal(workspace, "alpha")
    await _disk_connection(workspace, provider="yandex_disk", root="/contracts")
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")
    with workspace.scope():
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            key = (await eligible_sources("documents"))["sources"][0]["disk_key"]
            raw = {
                "task_type": "crm",
                "crm_entity_kind": "deal",
                "crm_deal_files": "yes",
                "crm_connection_ids": [str(cid)],
                "disk_key": [key],
            }
            for changes in [
                {"crm_entity_kind": "contact"},
                {"crm_entity_kind": "external_task"},
                {"crm_dry_run": "no"},
                {"crm_deal_files": "no"},
                {"crm_connection_ids": []},
                {"crm_connection_ids": [str(cid)] * 2},
                {"disk_key": [key, key]},
                {"disk_key": ["not-authorized"]},
            ]:
                with pytest.raises(ValueError):
                    await editor_plan(session, identity, raw | changes)
            with pytest.raises(ValueError, match="disk_confirmation_required"):
                await editor_plan(session, identity, raw, task_id=1, browser_session={}, creating=True)


async def test_mail_accounts_are_explicit_and_reopen_without_widening(workspace):
    mailbox, _ = await _connection(workspace)
    crm = await _portal(workspace, "hidden")
    async with AsyncClient(transport=ASGITransport(app=create_application()), base_url="http://testserver") as client:
        page, csrf = await _editor(client, workspace)
        assert [item["value"] for item in page.select("[name=mail_connection_ids]")] == [str(mailbox)]
        assert "только сохранённые метаданные писем" in page.text
        data = {
            "task_type": "mail",
            "intent": "publish",
            "_csrf": csrf,
            "title": "Mail",
            "mail_select": "selected",
            "mail_connection_ids": str(mailbox),
        }
        created = await client.post("/web/tasks/new", data=data)
        assert created.status_code == 303
        task_id = int(urlsplit(created.headers["location"]).path.split("/")[-1])
        reopened = await _basic_edit_and_reopen(client, task_id, "mail")
        assert [node["value"] for node in reopened.select("[name=mail_connection_ids][checked]")] == [str(mailbox)]
    with workspace.scope():
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            with pytest.raises(ValueError, match="resource_unavailable"):
                await editor_plan(session, identity, FormData({**data, "mail_connection_ids": str(crm)}))
            assert not await session.scalar(select(TaskRun.id).where(TaskRun.task_id == task_id))
