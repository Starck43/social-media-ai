"""PostgreSQL-backed tests for P22-T93 authorized work & calendar sources.

Run against disposable PostgreSQL (`test_schema` via `scripts/setup_test_db.py`):
    pytest -q tests/work_sources/test_p22_t93_work_sources_db.py tests/web/test_p22_t86_source_parity.py
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
import typer
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.agent.toolset import work_tasks as tool
from app.core.database import async_session_maker
from app.integrations.bitrix24.crm_read import CrmReadGate
from app.integrations.external_tasks.bitrix24 import Bitrix24FixtureAdapter
from app.integrations.oauth.service import encode_secret_bundle
from app.integrations.task_resource_pins import WorkspaceConnectionPin
from app.jobs.dispatcher import _execute_claimed
from app.main import create_application
from app.models import SourceObject, Task, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.job_manager import JobManager
from app.services.planner.canonical_tasks import CreateTask, PlannerUnavailable, task_service
from app.services.work_sources import (
    FOLLOWUP_LINK_RELATION,
    ExternalWorkReadAdapter,
    FirstPartyPlannerCalendarAdapter,
    WorkDiscoveryFilter,
    WorkSourceAvailability,
    WorkSourceReauthRequired,
    WorkSourceRecordRestricted,
    create_canonical_followup_from_work_record,
    read_followup_provenance,
)
from cli.commands import work_tasks as cli
from tests.shared.web_session import access_token, session_cookie
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)


async def _seed_external_connections(ws) -> dict[str, int]:
    tenant_id = ws.tenants[0].id
    actor_id = ws.user.id
    future = datetime.now(timezone.utc) + timedelta(hours=6)

    async with async_session_maker() as session, session.begin():
        bx = WorkspaceConnection(
            tenant_id=tenant_id,
            owner_user_id=actor_id,
            platform="bitrix24",
            provider_id="bitrix24",
            auth_method="oauth",
            schema_version=1,
            config={},
            account_key="portal:t93-bitrix24.example.invalid",
            label="Synthetic Bitrix24 T93",
            state="verified",
        )
        jira = WorkspaceConnection(
            tenant_id=tenant_id,
            owner_user_id=actor_id,
            platform="jira_cloud",
            provider_id="jira_cloud",
            auth_method="oauth",
            schema_version=1,
            config={},
            account_key="portal:t93-jira.example.invalid",
            label="Synthetic Jira T93",
            state="verified",
        )
        slack = WorkspaceConnection(
            tenant_id=tenant_id,
            owner_user_id=actor_id,
            platform="slack",
            provider_id="slack",
            auth_method="oauth",
            schema_version=1,
            config={},
            account_key="portal:t93-slack.example.invalid",
            label="Synthetic Slack T93",
            state="unverified",
        )
        session.add_all([bx, jira, slack])
        await session.flush()

        session.add_all(
            [
                WorkspaceConnectionSecret(
                    connection_id=bx.id,
                    secret_encrypted=encode_secret_bundle(
                        access_token="synthetic-bx-token",
                        refresh_token=None,
                        scope="crm.read",
                        expires_at=future,
                    ),
                ),
                WorkspaceConnectionSecret(
                    connection_id=jira.id,
                    secret_encrypted=encode_secret_bundle(
                        access_token="synthetic-jira-token",
                        refresh_token=None,
                        scope="read:jira-work",
                        expires_at=future,
                    ),
                ),
            ]
        )
        await session.flush()
        return {"bitrix24": int(bx.id), "jira_cloud": int(jira.id), "slack": int(slack.id)}


@pytest.mark.asyncio
async def test_work_sources_discovery_parity_followup_provenance_and_run_execution(workspace, monkeypatch, capsys):
    require_isolated_schema()
    conns = await _seed_external_connections(workspace)
    tenant_id = workspace.tenants[0].id
    actor_id = workspace.user.id

    # 1. Planner-only flows remain unchanged; first-party planner/calendar discovery supports search/filter/paging.
    due_soon = datetime.now(timezone.utc) + timedelta(days=2)
    with workspace.scope():
        t_mine = await task_service.create(
            CreateTask(title="Подготовить квартальный отчёт", visibility="private", due_at=due_soon)
        )
        t_team = await task_service.create(
            CreateTask(title="Командный созвон по релизу", visibility="workspace", due_at=due_soon)
        )
        plain_list = await task_service.list(limit=20, view="mine")
        assert any(item.id == t_mine.id for item in plain_list["items"])

        first_party = FirstPartyPlannerCalendarAdapter()
        async with async_session_maker() as session:
            mine_page = await first_party.discover(
                session,
                scope="planner:mine",
                filters=WorkDiscoveryFilter(query="квартальный", limit=5),
            )
            assert mine_page.availability == WorkSourceAvailability.AVAILABLE
            assert [item.external_id for item in mine_page.items] == [str(t_mine.id)]

            cal_page = await first_party.discover(
                session,
                scope="calendar:workspace",
                filters=WorkDiscoveryFilter(query="релизу", limit=5),
            )
            assert any(item.external_id == f"task:{t_team.id}" for item in cal_page.items)

    # 2. Four-surface parity (Agent, API, Web, CLI) and honest provider inventory (gate off -> on).
    monkeypatch.setenv("CRM_READ_RELEASED", "0")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")
    with workspace.scope():
        gate_off = await tool.work_task_sources("work")
        inv_off = {entry["provider_id"]: entry for entry in gate_off["provider_inventory"]}
        assert inv_off["planner"]["availability"] == "available"
        assert inv_off["bitrix24"]["availability"] == "provider_disabled"
        assert inv_off["jira_cloud"]["availability"] == "provider_disabled"
        assert inv_off["slack"]["availability"] == "unavailable"
        assert inv_off["onec"]["availability"] == "unavailable"
        assert all(src["provider"] == "planner" for src in gate_off["sources"])

    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")
    with workspace.scope():
        expected = await tool.work_task_sources("work")
        inv_on = {entry["provider_id"]: entry for entry in expected["provider_inventory"]}
        assert inv_on["bitrix24"]["availability"] == "available"
        assert inv_on["bitrix24"]["fixture_only"] is True
        assert inv_on["bitrix24"]["selectable"] is True
        assert any(src["provider"] == "bitrix24" for src in expected["sources"])
        # No secrets, tokens, or raw account keys leak in discovery payloads.
        serialized = repr(expected)
        assert "synthetic-bx-token" not in serialized
        assert "synthetic-jira-token" not in serialized
        assert "portal:t93-" not in serialized

    app = create_application()
    for user in (workspace.user, workspace.other_user):
        headers = {"Authorization": "Bearer " + access_token(user), "X-Tenant-Id": str(tenant_id)}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            api = await client.get("/api/v2/tasks/eligible-sources?task_kind=work", headers=headers)
            client.cookies.set("session", session_cookie(user, tenant_id), domain="testserver.local")
            web = await client.get("/web/tasks/eligible-sources?task_kind=work")
            if user.id == workspace.user.id:
                assert api.status_code == web.status_code == 200
                assert api.json() == web.json() == expected
            else:
                assert api.status_code == web.status_code == 403
                assert "Synthetic Bitrix24 T93" not in api.text + web.text

    monkeypatch.setitem(cli._SCOPE, "tenant", str(tenant_id))
    monkeypatch.setitem(cli._SCOPE, "user", str(workspace.user.id))
    capsys.readouterr()
    await asyncio.to_thread(cli.sources_cmd, "work")
    assert json.loads(capsys.readouterr().out) == expected

    monkeypatch.setitem(cli._SCOPE, "user", str(workspace.other_user.id))
    with pytest.raises((typer.Exit, PermissionError)):
        await asyncio.to_thread(cli.sources_cmd, "work")
    assert "Synthetic Bitrix24 T93" not in capsys.readouterr().out

    # 3. Fixture external work discovery + replay-safe canonical follow-up citing upstream record.
    bx_fixture = Bitrix24FixtureAdapter(tenant_id=tenant_id, connection_id=conns["bitrix24"], actor_id=actor_id)
    bx_reader = ExternalWorkReadAdapter(
        provider_id="bitrix24",
        adapter=bx_fixture,
        crm_gate=CrmReadGate(released=True, fixture_only=True),
    )

    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            conn_row = await session.get(WorkspaceConnection, conns["bitrix24"])
            pin = WorkspaceConnectionPin.from_connection(conn_row)

            page1 = await bx_reader.discover(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                connection_id=conns["bitrix24"],
                credential_pin=pin,
                filters=WorkDiscoveryFilter(limit=1),
            )
            assert [item.external_id for item in page1.items] == ["7"]
            assert page1.next_cursor == "8" and page1.truncated is True

            page2 = await bx_reader.discover(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                connection_id=conns["bitrix24"],
                credential_pin=pin,
                filters=WorkDiscoveryFilter(cursor=page1.next_cursor, limit=1),
            )
            assert [item.external_id for item in page2.items] == ["8"]

            followup1 = await create_canonical_followup_from_work_record(
                session,
                read_adapter=bx_reader,
                connection_id=conns["bitrix24"],
                external_id="7",
                title="Проверить статус внешней задачи #7",
                credential_pin=pin,
            )
            assert followup1.created is True
            assert followup1.relation == FOLLOWUP_LINK_RELATION
            assert followup1.source_key == f"external:{conns['bitrix24']}:7"

            # Verify canonical local task has no mirror schedule and is linked via TaskSourceLink.
            local_task = await session.get(Task, followup1.task_id)
            assert local_task is not None
            assert local_task.visibility == "private"
            assert local_task.recurrence is None

            # Repeat follow-up is replay-safe (reuses same task, no duplicate).
            followup2 = await create_canonical_followup_from_work_record(
                session,
                read_adapter=bx_reader,
                connection_id=conns["bitrix24"],
                external_id="7",
                title="Повторный вызов",
                credential_pin=pin,
            )
            assert followup2.created is False
            assert followup2.task_id == followup1.task_id

            provenance = await read_followup_provenance(session, task_id=followup1.task_id)
            assert len(provenance) == 1
            assert provenance[0]["source_key"] == f"external:{conns['bitrix24']}:7"
            assert provenance[0]["details"]["evidence"] == "fixture"
            assert provenance[0]["details"]["read_only"] is True

            # Hidden / restricted upstream record fails closed (no task or SourceObject created).
            with pytest.raises(WorkSourceRecordRestricted):
                await create_canonical_followup_from_work_record(
                    session,
                    read_adapter=bx_reader,
                    connection_id=conns["bitrix24"],
                    external_id="999",
                    credential_pin=pin,
                )
            hidden_obj = await session.scalar(
                select(SourceObject.id).where(
                    SourceObject.tenant_id == tenant_id,
                    SourceObject.external_id == f"external:{conns['bitrix24']}:999",
                )
            )
            assert hidden_obj is None

        # Cross-tenant isolation: Tenant B cannot read Tenant A's follow-up provenance.
        with workspace.scope(1):
            async with async_session_maker() as session:
                with pytest.raises((PlannerUnavailable, PermissionError)):
                    await read_followup_provenance(session, task_id=followup1.task_id)

        # 4. Revoked credentials fail closed (REAUTH_REQUIRED, never misrepresented as empty).
        async with async_session_maker() as session, session.begin():
            conn_row = await session.get(WorkspaceConnection, conns["bitrix24"])
            conn_row.state = "reauth"

        after_reauth = await tool.work_task_sources("work")
        assert all(src["provider"] != "bitrix24" for src in after_reauth["sources"])
        inv_reauth = {entry["provider_id"]: entry for entry in after_reauth["provider_inventory"]}
        assert inv_reauth["bitrix24"]["availability"] == "reauth_required"

        async with async_session_maker() as session:
            with pytest.raises(WorkSourceReauthRequired):
                await bx_reader.discover(
                    session,
                    tenant_id=tenant_id,
                    actor_id=actor_id,
                    connection_id=conns["bitrix24"],
                    credential_pin=pin,
                )
        assert bx_fixture.attempts == []

        # 5. Canonical TaskRun execution + run provenance for `planner.read_calendar`.
        work_card = await task_service.create(CreateTask(title="Сводка планировщика T93"))
        work_plan_dict = {
            "steps": [
                {
                    "name": "read_work",
                    "operation": "planner.read_calendar",
                    "parameters": {"scope": "mine", "query": "квартальный", "max_items": 10},
                }
            ],
            "trigger": {"type": "once"},
        }
        preview = await tool.work_task_preview(work_card.id, work_plan_dict)
        assert preview["runnable"] is True
        assert preview["operations"] == ["planner.read_calendar"]

        published = await tool.work_task_publish(work_card.id, preview["task_version"], work_plan_dict)
        receipt = await tool.work_task_run(work_card.id, "t93-work-run", published["revision"])
        job = await JobManager.claim_job(receipt["job_id"])
        assert job is not None
        outcome = await _execute_claimed(job)
        assert outcome["status"] == "done", outcome

        run_results = await tool.work_task_results(receipt["run_id"])
        items = run_results.get("items") or []
        assert any(
            art.get("kind") == "work_calendar_snapshot"
            and art.get("read_only") is True
            and f"planner:task:{tenant_id}:{t_mine.id}" in (art.get("source_keys") or [])
            for art in items
        ), run_results
        assert any(
            src.get("provider") == "planner"
            and src.get("scope") == "planner:mine"
            and src.get("availability") == "available"
            and src.get("count") == 1
            for src in (run_results.get("sources") or [])
        ), run_results
