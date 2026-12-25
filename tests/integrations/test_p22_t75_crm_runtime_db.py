"""Real PostgreSQL acceptance tests for P22-T75 CRM runtime wiring (no live Bitrix24 I/O)."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, text, update

from app.core.config import settings
from app.core.database import async_session_maker
from app.integrations.catalog import CATALOG_VERSION
from app.jobs.dispatcher import _execute_claimed
from app.models import AgentScenario
from app.models.contacts.core import Contact, ContactIdentity
from app.models.integrations.connection import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.job_manager import JobManager
from app.models.planner import LegacyTaskId
from app.models.planner.execution_plan import TaskPlanBinding
from app.models.planner.task_run import TaskRun
from app.services import task_run_crm
from app.services.ai.scenario_templates import expand_template
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.types import ActionType
from app.utils.crypto import encrypt_secret
from app.web import task_editor
from scripts.backfill_legacy_tasks import legacy_backfill_service
from tests.shared.legacy_schedules import AgentTask
from tests.shared.legacy_task_creation import seed_legacy_mirror
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _crm_connection(
    workspace,
    *,
    label: str = "Bitrix24 Main",
    state: str = "verified",
    is_active: bool = True,
    with_secret: bool = True,
) -> int:
    domain = f"portal-{uuid4().hex[:8]}.bitrix24.invalid"
    async with async_session_maker() as session, session.begin():
        conn = WorkspaceConnection(
            tenant_id=workspace.tenants[0].id,
            owner_user_id=workspace.user.id,
            platform="bitrix24",
            provider_id="bitrix24",
            auth_method="oauth_token",
            schema_version=CATALOG_VERSION,
            label=label,
            account_key=domain,
            config={"domain": domain},
            state=state,
            is_active=is_active,
        )
        session.add(conn)
        await session.flush()
        if with_secret:
            session.add(
                WorkspaceConnectionSecret(
                    connection_id=conn.id,
                    secret_encrypted=encrypt_secret(json.dumps({"access_token": "synthetic-bitrix-token"})),
                )
            )
        return conn.id


async def _crm_scenario_from_template(workspace) -> int:
    draft = expand_template("crm_contacts_to_core")
    async with async_session_maker() as session, session.begin():
        row = AgentScenario(
            tenant_id=workspace.tenants[0].id,
            name=f"CRM Contacts {uuid4().hex[:6]}",
            description=draft.description,
            task_type=draft.task_type,
            thinking_effort=draft.thinking_effort,
            content_types=list(draft.content_types),
            analysis_types=list(draft.analysis_types),
            scope=dict(draft.scope),
            base_prompt=draft.base_prompt,
            is_active=True,
        )
        session.add(row)
        await session.flush()
        return row.id


async def _cleanup_crm_data(tenant_id: int) -> None:
    async with async_session_maker() as session, session.begin():
        await session.execute(delete(ContactIdentity).where(ContactIdentity.tenant_id == tenant_id))
        await session.execute(delete(Contact).where(Contact.tenant_id == tenant_id))


async def _run_job_to_completion(job_id: int) -> dict:
    claim = await JobManager.claim_job(job_id)
    assert claim is not None
    return await _execute_claimed(claim)


async def test_crm_template_instantiation_dry_run_preview_and_live_import(workspace, monkeypatch):
    require_isolated_schema()
    tenant_id = workspace.tenants[0].id
    await _cleanup_crm_data(tenant_id)
    conn_id = await _crm_connection(workspace, label="Bitrix24 Primary")
    scenario_id = await _crm_scenario_from_template(workspace)

    fake_contacts = [
        {
            "ID": "101",
            "NAME": "Ivan",
            "LAST_NAME": "Petrov",
            "EMAIL": [{"VALUE": "ivan.petrov@example.invalid"}],
            "BIRTHDATE": "1990-05-14",
            "DATE_MODIFY": "2026-04-01T10:00:00+00:00",
        },
        {
            "ID": "102",
            "NAME": "Ivan Duplicate",
            "EMAIL": [{"VALUE": "IVAN.PETROV@example.invalid"}],
            "DATE_MODIFY": "2026-04-01T10:05:00+00:00",
        },
        {
            "ID": "103",
            "NAME": "Elena",
            "LAST_NAME": "Smirnova",
            "EMAIL": [{"VALUE": "elena@example.invalid"}],
            "DATE_MODIFY": "2026-04-01T10:10:00+00:00",
        },
    ]

    async def fake_call(*, tenant_id, actor_id, connection_id, method_name, params=None, session=None):
        assert method_name == "crm.contact.list"
        assert connection_id == conn_id
        return {"result": fake_contacts}

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")

    with workspace.scope():
        task = await task_service.create(CreateTask(title="CRM dry-run & live import"))
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            dry_plan, _ = await task_editor.editor_plan(
                session,
                identity,
                {"task_type": "crm", "crm_connection_ids": [str(conn_id)], "crm_scenario_id": str(scenario_id)},
            )
        assert dry_plan["steps"][0]["parameters"]["dry_run"] is True
        assert dry_plan["steps"][0]["parameters"]["connection"] == conn_id

        published_dry = await execution_plan_service.publish(
            task.id, task.version, json.dumps(dry_plan), require_runnable=True
        )
        async with async_session_maker() as session:
            binding_row = await session.scalar(
                select(TaskPlanBinding).where(
                    TaskPlanBinding.tenant_id == tenant_id,
                    TaskPlanBinding.task_id == task.id,
                )
            )
            assert binding_row is not None
            assert binding_row.kind == "crm"
            assert binding_row.connection_id == conn_id

        # P22-T12: replay a legacy schedule beside a native CRM plan.
        before = await execution_plan_service.get_plan(task.id)
        async with async_session_maker() as session, session.begin():
            legacy = AgentTask(tenant_id=tenant_id, name="Mixed schedule", job_type="collect", cron_expr="0 8 * * *")
            session.add(legacy)
            await session.flush()
            mirror = await seed_legacy_mirror(session, legacy, owner_user_id=workspace.user.id)
            run = await legacy_backfill_service.start(session, tenant_id=tenant_id)
            report = await legacy_backfill_service.process(session, run)
            assert report["status"] == "completed" and not report["counts"]["unresolved"]
        async with async_session_maker() as session:
            alias = (await session.scalars(select(LegacyTaskId).filter_by(tenant_id=tenant_id))).one()
            assert alias.task_id == mirror.id != task.id
            bindings = (
                await session.scalars(select(TaskPlanBinding).filter_by(tenant_id=tenant_id, task_id=task.id))
            ).all()
            assert [(b.kind, b.connection_id, b.revision) for b in bindings] == [
                ("crm", conn_id, published_dry.revision)
            ]
        assert await execution_plan_service.get_plan(task.id) == before

        admitted = await task_run_service.admit_manual(
            task.id, expected_revision=published_dry.revision, request_key=f"crm-dry-{uuid4().hex[:8]}"
        )
        outcome_dry = await _run_job_to_completion(admitted.job_id)
        assert outcome_dry["status"] == "done"

        results = await task_run_service.results(admitted.run_id)
        crm_res = results["crm"]
        assert crm_res["summary"]["dry_run"] is True
        assert crm_res["summary"]["evidence"] == "fixture"
        assert crm_res["summary"]["would_create"] == 2
        assert crm_res["summary"]["duplicates"] == 1
        assert crm_res["summary"]["written"] == 0
        serialized = json.dumps(results)
        assert "ivan.petrov@example.invalid" not in serialized
        assert "elena@example.invalid" not in serialized
        assert "Petrov" not in serialized

        async with async_session_maker() as session:
            contact_count = await session.scalar(select(func.count(Contact.id)).where(Contact.tenant_id == tenant_id))
            assert contact_count == 0

        # Confirm live import (dry_run=False) without fixture flag.
        monkeypatch.delenv("CRM_READ_FIXTURE_ONLY", raising=False)
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            live_plan, _ = await task_editor.editor_plan(
                session,
                identity,
                {
                    "task_type": "crm",
                    "crm_connection_ids": [str(conn_id)],
                    "crm_scenario_id": str(scenario_id),
                    "crm_dry_run_present": "1",
                },
            )
        assert live_plan["steps"][0]["parameters"]["dry_run"] is False
        current_ref = await execution_plan_service.get_reference(task.id)
        assert current_ref is not None
        published_live = await execution_plan_service.publish(
            task.id, current_ref.task_version, json.dumps(live_plan), require_runnable=True
        )
        admitted_live = await task_run_service.admit_manual(
            task.id, expected_revision=published_live.revision, request_key=f"crm-live-{uuid4().hex[:8]}"
        )
        outcome_live = await _run_job_to_completion(admitted_live.job_id)
        assert outcome_live["status"] == "done"

        live_results = await task_run_service.results(admitted_live.run_id)
        assert live_results["crm"]["summary"]["dry_run"] is False
        assert live_results["crm"]["summary"]["evidence"] == "live"
        assert live_results["crm"]["summary"]["created"] == 2
        assert live_results["crm"]["summary"]["duplicates"] == 1
        assert live_results["crm"]["summary"]["written"] == 2

        async with async_session_maker() as session:
            contacts = list(await session.scalars(select(Contact).where(Contact.tenant_id == tenant_id)))
            assert len(contacts) == 2
            assert {c.display_name_encrypted for c in contacts} == {"Ivan Petrov", "Elena Smirnova"}
            raw_rows = (
                await session.execute(
                    text(
                        f"SELECT display_name_encrypted, birthday_encrypted "
                        f"FROM {settings.DB_SCHEMA}.contacts WHERE tenant_id = :tid"
                    ),
                    {"tid": tenant_id},
                )
            ).all()
            for raw_name, raw_bday in raw_rows:
                assert "Ivan" not in (raw_name or "")
                assert "Elena" not in (raw_name or "")
                assert "1990-05-14" not in (raw_bday or "")

        # Re-run live import: updates existing contacts without duplicating Contact rows.
        admitted_rerun = await task_run_service.admit_manual(
            task.id, expected_revision=published_live.revision, request_key=f"crm-rerun-{uuid4().hex[:8]}"
        )
        outcome_rerun = await _run_job_to_completion(admitted_rerun.job_id)
        assert outcome_rerun["status"] == "done"
        rerun_results = await task_run_service.results(admitted_rerun.run_id)
        assert rerun_results["crm"]["summary"]["created"] == 0
        assert rerun_results["crm"]["summary"]["updated"] == 2
        async with async_session_maker() as session:
            contact_count = await session.scalar(select(func.count(Contact.id)).where(Contact.tenant_id == tenant_id))
            assert contact_count == 2


async def test_crm_two_connections_same_external_id_and_revocation_hides_results(workspace, monkeypatch):
    require_isolated_schema()
    tenant_id = workspace.tenants[0].id
    await _cleanup_crm_data(tenant_id)
    conn1 = await _crm_connection(workspace, label="Portal A")
    conn2 = await _crm_connection(workspace, label="Portal B")

    async def fake_call(*, tenant_id, actor_id, connection_id, method_name, params=None, session=None):
        return {
            "result": [
                {
                    "ID": "10",
                    "NAME": f"Contact {connection_id}",
                    "EMAIL": [{"VALUE": f"user-{connection_id}@example.invalid"}],
                    "DATE_MODIFY": "2026-04-02T10:00:00+00:00",
                }
            ]
        }

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")

    with workspace.scope():
        task = await task_service.create(CreateTask(title="CRM dual portal isolation"))
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            plan, _ = await task_editor.crm_plan(
                session,
                identity,
                {
                    "task_type": "crm",
                    "crm_connection_ids": [str(conn1), str(conn2)],
                    "crm_dry_run_present": "1",
                },
            )
        published = await execution_plan_service.publish(task.id, task.version, json.dumps(plan), require_runnable=True)
        admitted = await task_run_service.admit_manual(
            task.id, expected_revision=published.revision, request_key=f"crm-dual-{uuid4().hex[:8]}"
        )
        outcome = await _run_job_to_completion(admitted.job_id)
        assert outcome["status"] == "done"

        async with async_session_maker() as session:
            contacts = list(await session.scalars(select(Contact).where(Contact.tenant_id == tenant_id)))
            native_idents = list(
                await session.scalars(
                    select(ContactIdentity).where(
                        ContactIdentity.tenant_id == tenant_id,
                        ContactIdentity.kind == "bitrix24_contact",
                    )
                )
            )
            assert len(contacts) == 2
            assert {i.connection_id for i in native_idents} == {conn1, conn2}

        before_revoke = await task_run_service.results(admitted.run_id)
        assert sorted(before_revoke["crm"]["summary"]["connection_ids"]) == sorted([conn1, conn2])

        # Revoke connection 2 -> results() hides connection 2 while keeping connection 1 visible.
        async with async_session_maker() as session, session.begin():
            await session.execute(
                update(WorkspaceConnection).where(WorkspaceConnection.id == conn2).values(state="reauth")
            )
        after_revoke = await task_run_service.results(admitted.run_id)
        assert after_revoke["crm"]["summary"]["connection_ids"] == [conn1]
        assert [c["connection_id"] for c in after_revoke["crm"]["connections"]] == [conn1]


async def test_crm_fail_closed_gate_blocks_provider_calls(workspace, monkeypatch):
    require_isolated_schema()
    conn_id = await _crm_connection(workspace, label="Bitrix24 Gated")
    calls: list[str] = []

    async def fake_call(*, tenant_id, actor_id, connection_id, method_name, params=None, session=None):
        calls.append(method_name)
        return {"result": []}

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)
    monkeypatch.delenv("CRM_READ_RELEASED", raising=False)
    monkeypatch.delenv("CRM_READ_FIXTURE_ONLY", raising=False)

    with workspace.scope():
        task = await task_service.create(CreateTask(title="CRM fail closed"))
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            plan, _ = await task_editor.crm_plan(
                session,
                identity,
                {"task_type": "crm", "crm_connection_ids": [str(conn_id)]},
            )
        published = await execution_plan_service.publish(task.id, task.version, json.dumps(plan), require_runnable=True)
        admitted = await task_run_service.admit_manual(
            task.id, expected_revision=published.revision, request_key=f"crm-gated-{uuid4().hex[:8]}"
        )
        await _run_job_to_completion(admitted.job_id)

        async with async_session_maker() as session:
            run_row = await session.get(TaskRun, admitted.run_id)
            assert run_row is not None
            assert run_row.status in {"failed", "partial", "stopped", "blocked"}
            assert "crm_read_not_released" in json.dumps(run_row.result or {})
        assert calls == []
