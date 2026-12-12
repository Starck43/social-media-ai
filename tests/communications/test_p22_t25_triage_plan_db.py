"""PostgreSQL acceptance tests for P22-T25: messages.triage plan step & proposal-to-task approval.

Deferred to the local PostgreSQL lane (isolated schema, `DB_TEST_SCHEMA != DB_SCHEMA`).
Exercises the full real stack — plan preview/publish, scheduled trigger, worker execution,
T10 `messages.store_groups -> messages.triage`, all-connected / selected multi-channel
`messages.read_connected -> messages.group_by_sender -> messages.triage`, pinned scenario
validation, live account authorization recheck, `proposal:planner_task:{thread_id}` approval
into one canonical `Task`, importance/urgency separation, idempotent replay, and live-checked
thread evidence citations — with only the IMAP read transport doubled.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from app.api.v2 import tasks as api
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.task_resource_pins import WorkspaceAccountPin
from app.jobs.dispatcher import _execute_claimed
from app.models import (
    AgentScenario,
    BusinessCommand,
    Contact,
    TaskPlanRevision,
    WorkspaceConnection,
    WorkspaceConnectionSecret,
)
from app.models.communications.message import MessageThread
from app.models.managers.job_manager import JobManager
from app.models.planner import Task, TaskDecision, TaskDecisionLink, TaskRun, TaskTrigger
from app.schemas.work_tasks import PlanPublication, WorkTaskCreate
from app.services import task_run_operations
from app.services.ai.scenario import scenario_service
from app.services.communications.commitments import commitment_service
from app.services.communications.ingest import IngestMessageInput, ingest
from app.services.communications.triage import TRIAGE_FYI, TRIAGE_NEEDS_REPLY
from app.services.communications.triage_tasks import TRIAGE_TASK_CAPABILITY, TriageTaskError, triage_task_service
from app.services.execution_plan_contracts import ExecutionPlan, ExecutionPlanError
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_chat import _latest_definition
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_correspondence import visible_triage_results
from app.services.task_run_triggers import task_trigger_service
from app.services.workspace.task_queries import task_page
from tests.jobs.test_p22_t03_execution_plan_db import _connection
from tests.shared.execution_plan_payloads import mail_plan
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

UTC = timezone.utc
SENT_AT = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def _envelope_row(uid, sender, subject, external, sent_at=SENT_AT, in_reply_to=None, recipient=""):
    return (4301, uid, sender, recipient, subject, sent_at, external, in_reply_to)


async def _create_mail_scenario(workspace, *, name="Сортировка почты по важности", is_active=True, tenant_index=0):
    async with async_session_maker() as session, session.begin():
        scenario = AgentScenario(
            tenant_id=workspace.tenants[tenant_index].id,
            name=name,
            task_type="mail",
            thinking_effort="medium",
            content_types=[],
            analysis_types=["summary"],
            scope={},
            base_prompt="Классифицируй входящие обращения по срочности ответа.",
            is_active=is_active,
        )
        session.add(scenario)
        await session.flush()
        return scenario.id


async def _second_connection(workspace, *, provider_id="yandex_mail", account_key="second@example.invalid"):
    async with async_session_maker() as session, session.begin():
        connection = WorkspaceConnection(
            tenant_id=workspace.tenants[0].id,
            owner_user_id=workspace.user.id,
            platform=provider_id,
            provider_id=provider_id,
            auth_method="app_password",
            schema_version=CATALOG_VERSION,
            label=f"Synthetic {provider_id}",
            account_key=account_key,
            config={"imap_folders": ["INBOX"]},
            is_active=True,
            state="verified",
        )
        session.add(connection)
        await session.flush()
        session.add(WorkspaceConnectionSecret(connection_id=connection.id, secret_encrypted="synthetic-fixture"))
        return connection.id, WorkspaceAccountPin.from_connection(connection).digest


async def _dispatch_job(job_id: int) -> dict:
    job = await JobManager.claim_job(job_id)
    assert job is not None
    return await _execute_claimed(job)


async def test_scheduled_store_groups_to_triage_preserves_mailbox_counts_and_keeps_legacy_plan(workspace, monkeypatch):
    require_isolated_schema()
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)

    conn_a, pin_a = await _connection(workspace)
    conn_b, pin_b = await _second_connection(workspace)
    scenario_id = await _create_mail_scenario(workspace)

    rows_by_login = {
        "synthetic@example.invalid": [
            _envelope_row(
                1, "Client <client@example.invalid>", "Срочно: нужен договор сегодня?", "<m-urgent@ex.invalid>"
            ),
        ],
        "second@example.invalid": [
            _envelope_row(
                2,
                "Newsletter <noreply@news.example.invalid>",
                "Еженедельный дайджест unsubscribe",
                "<m-fyi@ex.invalid>",
                SENT_AT + timedelta(minutes=5),
            ),
        ],
    }
    monkeypatch.setattr(
        task_run_operations,
        "_read_folder",
        lambda _p, login, _pw, _f, _l, _c: rows_by_login[login],
    )
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")

    # 1. Existing plan ending at messages.store_groups stays valid and executable.
    legacy_plan = mail_plan(conn_a, pin_a)
    with workspace.scope():
        legacy_task = await api.create_task(WorkTaskCreate(title="Legacy store_groups only"))
        await api.publish_plan(PlanPublication(plan=legacy_plan, expected_version=legacy_task.version), legacy_task.id)
        legacy_run = await api.run_task(legacy_task.id, "p22-t25-legacy-store")
    legacy_outcome = await _dispatch_job(legacy_run.job_id)
    assert legacy_outcome["status"] == "done"

    # 2. Scheduled two-mailbox T10 ingestion -> messages.triage plan with pinned scenario.
    triage_plan = mail_plan(conn_a, pin_a)
    triage_plan["bindings"].append(
        {
            "name": "inbox2",
            "capability": "yandex_mail.headers.read",
            "resource_id": conn_b,
            "path": "INBOX",
            "workspace_account": pin_b,
        }
    )
    triage_plan["steps"][0]["name"] = "read1"
    triage_plan["steps"].insert(1, {**triage_plan["steps"][0], "name": "read2", "bindings": ["inbox2"]})
    triage_plan["steps"][2]["inputs"] = {"mail": ["read1", "read2"]}
    triage_plan["steps"].append(
        {
            "name": "triage",
            "operation": "messages.triage",
            "inputs": {"threads": ["save"]},
            "scenario_id": scenario_id,
        }
    )
    triage_plan["trigger"] = {"type": "schedule", "cron": "0 9 * * 1-5", "timezone": "Europe/Moscow"}
    triage_plan["pay_with_own_account"] = True

    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="Сортировка почты по важности"))
        await api.publish_plan(PlanPublication(plan=triage_plan, expected_version=task.version), task.id)
        receipt = await api.run_task(task.id, "p22-t25-triage-run-1")

    outcome = await _dispatch_job(receipt.job_id)
    assert outcome["status"] == "done"

    async with async_session_maker() as session:
        run = await session.get(TaskRun, receipt.run_id)
        assert run is not None and run.status == "done"
        triage_artifacts = (run.result or {}).get("artifacts", {}).get("triage", [])
        summary = next(item for item in triage_artifacts if item["kind"] == "triage_summary")
        assert summary["scenario_id"] == scenario_id
        assert summary["counts_by_category"] == {"needs_reply": 1, "fyi": 1, "can_wait": 0, "uncertain": 0}
        assert summary["persisted_body_cache"] is False
        assert summary["indexed_body"] is False

        thread_items = [item for item in triage_artifacts if item["kind"] == "triage_thread"]
        assert len(thread_items) == 2
        by_conn = {item["connection_id"]: item for item in thread_items}
        assert by_conn[conn_a]["category"] == TRIAGE_NEEDS_REPLY
        assert by_conn[conn_a]["basis"] == "deterministic_baseline"
        assert by_conn[conn_b]["category"] == TRIAGE_FYI
        assert by_conn[conn_b]["basis"] == "deterministic_baseline"
        assert all(item["basis"] != "model_assisted" for item in thread_items)
        assert all(item["reason"].strip() for item in thread_items)
        assert all("body" not in item for item in thread_items)

        with workspace.scope():
            visible = await visible_triage_results(session, run, (workspace.tenants[0].id, workspace.user.id, "owner"))
        assert visible["counts_by_category"] == {"needs_reply": 1, "fyi": 1, "can_wait": 0, "uncertain": 0}
        assert {item["connection_id"] for item in visible["items"]} == {conn_a, conn_b}

    with workspace.scope():
        api_res = await api.run_results(receipt.run_id)
    assert api_res["triage"]["counts_by_category"] == {"needs_reply": 1, "fyi": 1, "can_wait": 0, "uncertain": 0}
    assert {item["connection_id"] for item in api_res["triage"]["items"]} == {conn_a, conn_b}


async def test_all_connected_and_selected_scope_triage_and_revocation_recheck(workspace, monkeypatch):
    require_isolated_schema()
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)

    conn_mail, _ = await _connection(workspace)
    conn_second, _ = await _second_connection(
        workspace, provider_id="yandex_mail", account_key="tg-peer@example.invalid"
    )
    scenario_id = await _create_mail_scenario(workspace)

    # Ingest one email thread on conn_mail and one telegram thread on conn_second.
    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            res_a = await ingest(
                session,
                IngestMessageInput(
                    connection_id=conn_mail,
                    channel="email",
                    original_id="INBOX:1:10",
                    direction="inbound",
                    sent_at=SENT_AT - timedelta(minutes=10),
                    subject="Срочно: проверьте спецификацию?",
                    sender="buyer@example.invalid",
                    recipient="synthetic@example.invalid",
                ),
            )
            res_b = await ingest(
                session,
                IngestMessageInput(
                    connection_id=conn_second,
                    channel="telegram",
                    original_id="tg:chat:100",
                    direction="inbound",
                    sent_at=SENT_AT - timedelta(minutes=5),
                    subject="Новости канала newsletter",
                    sender="bot@example.invalid",
                    recipient="tg-peer@example.invalid",
                ),
            )
            thread_a_id, thread_b_id = res_a.thread.id, res_b.thread.id

    # 1. Explicitly narrowed scope: only conn_mail is read and triaged (never unscoped conn_second).
    selected_plan = {
        "bindings": [],
        "steps": [
            {
                "name": "read",
                "operation": "messages.read_connected",
                "account_scope": "selected",
                "connection_ids": [conn_mail],
            },
            {"name": "group", "operation": "messages.group_by_sender", "inputs": {"messages": ["read"]}},
            {
                "name": "triage",
                "operation": "messages.triage",
                "inputs": {"threads": ["group"]},
                "scenario_id": scenario_id,
            },
        ],
        "trigger": {"type": "schedule", "cron": "0 10 * * *", "timezone": "Europe/Moscow"},
        "pay_with_own_account": True,
    }
    with workspace.scope():
        task_sel = await api.create_task(WorkTaskCreate(title="Selected scope triage"))
        await api.publish_plan(PlanPublication(plan=selected_plan, expected_version=task_sel.version), task_sel.id)
        rec_sel = await api.run_task(task_sel.id, "p22-t25-selected-scope")
    assert (await _dispatch_job(rec_sel.job_id))["status"] == "done"

    async with async_session_maker() as session:
        run_sel = await session.get(TaskRun, rec_sel.run_id)
        items_sel = [i for i in run_sel.result["artifacts"]["triage"] if i["kind"] == "triage_thread"]
        assert [i["thread_id"] for i in items_sel] == [thread_a_id]
        assert items_sel[0]["connection_id"] == conn_mail

    # 2. All-connected scope covers both channels, and revoking conn_second hides it from live view.
    all_plan = {
        "bindings": [],
        "steps": [
            {"name": "read", "operation": "messages.read_connected", "account_scope": "all_connected"},
            {"name": "group", "operation": "messages.group_by_sender", "inputs": {"messages": ["read"]}},
            {
                "name": "triage",
                "operation": "messages.triage",
                "inputs": {"threads": ["group"]},
                "scenario_id": scenario_id,
            },
        ],
        "trigger": {"type": "schedule", "cron": "0 10 * * *", "timezone": "Europe/Moscow"},
        "pay_with_own_account": True,
    }
    with workspace.scope():
        task_all = await api.create_task(WorkTaskCreate(title="All-connected triage"))
        await api.publish_plan(PlanPublication(plan=all_plan, expected_version=task_all.version), task_all.id)
        rec_all = await api.run_task(task_all.id, "p22-t25-all-scope")
    assert (await _dispatch_job(rec_all.job_id))["status"] == "done"

    async with async_session_maker() as session, session.begin():
        run_all = await session.get(TaskRun, rec_all.run_id)
        items_all = [i for i in run_all.result["artifacts"]["triage"] if i["kind"] == "triage_thread"]
        assert {i["thread_id"] for i in items_all} == {thread_a_id, thread_b_id}
        assert {i["channel"] for i in items_all} == {"email", "telegram"}

        # Revoke conn_second -> live read recheck must drop thread_b_id.
        conn_row = await session.get(WorkspaceConnection, conn_second)
        conn_row.state = "reauth"
        await session.flush()

        with workspace.scope():
            visible = await visible_triage_results(
                session, run_all, (workspace.tenants[0].id, workspace.user.id, "owner")
            )
        assert [i["thread_id"] for i in visible["items"]] == [thread_a_id]


async def test_triage_scenario_binding_and_permission_refusals(workspace):
    require_isolated_schema()
    conn_id, pin = await _connection(workspace)
    inactive_scenario_id = await _create_mail_scenario(workspace, name="Inactive", is_active=False)
    other_tenant_scenario_id = await _create_mail_scenario(workspace, name="Other tenant", tenant_index=1)
    active_scenario_id = await _create_mail_scenario(workspace, name="Active")

    with workspace.scope():
        task = await task_service.create(CreateTask(title="Guard checks"))

        # Missing scenario on messages.triage -> invalid_scenario_binding (and normalized by preview).
        no_sc = mail_plan(conn_id, pin)
        no_sc["steps"].append({"name": "triage", "operation": "messages.triage", "inputs": {"threads": ["save"]}})
        with pytest.raises(ValidationError, match="invalid_scenario_binding"):
            ExecutionPlan.model_validate_json(json.dumps(no_sc))
        with pytest.raises(ExecutionPlanError, match="invalid_execution_plan"):
            await execution_plan_service.preview(task.id, json.dumps(no_sc))

        # Inactive or cross-tenant scenario -> scenario_unavailable.
        for bad_sc in (inactive_scenario_id, other_tenant_scenario_id):
            bad_plan = mail_plan(conn_id, pin)
            bad_plan["steps"].append(
                {
                    "name": "triage",
                    "operation": "messages.triage",
                    "inputs": {"threads": ["save"]},
                    "scenario_id": bad_sc,
                }
            )
            bad_plan["pay_with_own_account"] = True
            with pytest.raises(ExecutionPlanError, match="scenario_unavailable"):
                await execution_plan_service.preview(task.id, json.dumps(bad_plan))

    # Actor without unifiedmessage VIEW is refused when previewing messages.triage.
    grants_no_msg = frozenset(g for g in workspace_grants("owner") if g[0] != "unifiedmessage")
    valid_plan = {
        "bindings": [],
        "steps": [
            {"name": "read", "operation": "messages.read_connected"},
            {"name": "group", "operation": "messages.group_by_sender", "inputs": {"messages": ["read"]}},
            {
                "name": "triage",
                "operation": "messages.triage",
                "inputs": {"threads": ["group"]},
                "scenario_id": active_scenario_id,
            },
        ],
        "trigger": {"type": "once"},
        "pay_with_own_account": True,
    }
    with workspace.scope(grants=grants_no_msg):
        with pytest.raises(ExecutionPlanError, match="resource_unavailable"):
            await execution_plan_service.preview(task.id, json.dumps(valid_plan))


async def test_approve_triage_proposal_creates_one_canonical_task_links_evidence_and_is_idempotent(workspace):
    require_isolated_schema()
    conn_id, _ = await _connection(workspace)
    tenant_id = workspace.tenants[0].id

    async with async_session_maker() as session, session.begin():
        contact = Contact(tenant_id=tenant_id, display_name_encrypted="ООО Вектор")
        session.add(contact)
        await session.flush()
        contact_id = contact.id

    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            ing1 = await ingest(
                session,
                IngestMessageInput(
                    connection_id=conn_id,
                    channel="email",
                    original_id="INBOX:1:701",
                    direction="inbound",
                    sent_at=SENT_AT,
                    subject="Срочно: согласуйте смету сегодня?",
                    sender="director@vektor.example.invalid",
                    recipient="synthetic@example.invalid",
                ),
            )
            th1 = await session.get(MessageThread, ing1.thread.id)
            assert th1 is not None
            th1.contact_id = contact_id
            ing2 = await ingest(
                session,
                IngestMessageInput(
                    connection_id=conn_id,
                    channel="email",
                    original_id="INBOX:1:702",
                    direction="inbound",
                    sent_at=SENT_AT + timedelta(minutes=1),
                    subject="Срочно: второй неутверждённый диалог?",
                    sender="other@vektor.example.invalid",
                    recipient="synthetic@example.invalid",
                ),
            )
            approved_thread_id = ing1.thread.id
            unapproved_thread_id = ing2.thread.id
            # Create an independent non-mail high-priority task to verify Deliverable 4 separation.
            standalone_important = await task_service.create(
                CreateTask(title="Важная задача без переписки", priority="high"),
                session=session,
            )

        # Approve proposal:planner_task:{approved_thread_id} behind explicit human approval.
        async with async_session_maker() as session, session.begin():
            first = await triage_task_service.approve_proposal(
                session,
                thread_id=approved_thread_id,
                proposal_id=f"proposal:planner_task:{approved_thread_id}",
            )
        assert first["created"] is True
        assert first["idempotent_replay"] is False
        assert first["priority"] == "high"
        assert first["citation_ref"] == f"communication_thread:{approved_thread_id}"
        assert first["citation_url"] == f"/communications?thread_id={approved_thread_id}"
        task_id = first["task_id"]

        # Re-approving the same thread proposal is idempotent — no duplicate task/command/decision/link.
        async with async_session_maker() as session, session.begin():
            replay = await triage_task_service.approve_proposal(
                session,
                thread_id=approved_thread_id,
                proposal_id=f"proposal:planner_task:{approved_thread_id}",
            )
        assert replay["created"] is False
        assert replay["idempotent_replay"] is True
        assert replay["task_id"] == task_id

        # Verify DB counts, task fields, Deliverable 4 importance separation, and live evidence citation.
        async with async_session_maker() as session:
            task_row = await session.get(Task, task_id)
            assert task_row is not None
            assert task_row.priority == "high"
            assert task_row.contact_id == contact_id
            assert task_row.category == "triage"
            assert f"communication_thread:{approved_thread_id}" in (task_row.description_encrypted or "")

            assert (
                await session.scalar(
                    select(func.count(BusinessCommand.id)).where(
                        BusinessCommand.tenant_id == tenant_id,
                        BusinessCommand.capability == TRIAGE_TASK_CAPABILITY,
                    )
                )
                == 1
            )
            assert (
                await session.scalar(
                    select(func.count(TaskDecision.id)).where(
                        TaskDecision.tenant_id == tenant_id,
                        TaskDecision.task_id == task_id,
                        TaskDecision.outcome == "accepted",
                    )
                )
                == 1
            )
            assert (
                await session.scalar(
                    select(func.count(TaskDecisionLink.task_id)).where(
                        TaskDecisionLink.tenant_id == tenant_id,
                        TaskDecisionLink.task_id == task_id,
                        TaskDecisionLink.source == "command",
                    )
                )
                == 1
            )

            assert (
                await session.scalar(
                    select(func.count(Task.id)).where(Task.tenant_id == tenant_id, Task.deleted_at.is_(None))
                )
                == 2
            )
            assert unapproved_thread_id != approved_thread_id

            # Live citation check via commitment_service.resolve_citation (used by task detail card).
            ev_ok = await commitment_service.resolve_citation(session, task_id)
            assert ev_ok["is_commitment"] is False
            assert ev_ok["is_triage_task"] is True
            assert ev_ok["citation_status"] == "available"
            assert ev_ok["citation_href"] == f"/communications?thread_id={approved_thread_id}"
            assert ev_ok["counterparty"] == "ООО Вектор"

        # Both approved triage task and standalone high-priority task appear in «Важные»;
        # the unapproved urgent thread created NO task.
        important_page = await task_page(
            scope="mine",
            filters=("important",),
            timezone_name="Europe/Moscow",
            now=SENT_AT,
        )
        important_ids = {item["id"] for item in important_page["items"]}
        assert task_id in important_ids
        assert standalone_important.id in important_ids

    # Without comms.message VIEW, evidence degrades cleanly to permission_denied.
    grants_no_msg = frozenset(g for g in workspace_grants("owner") if g[0] != "unifiedmessage")
    with tenant_scope(tenant_id), permission_scope(workspace.user, member_grants=grants_no_msg):
        async with async_session_maker() as session:
            ev_denied = await commitment_service.resolve_citation(session, task_id)
            assert ev_denied["is_triage_task"] is True
            assert ev_denied["citation_status"] == "permission_denied"

    # Revoking the connection degrades evidence cleanly to source_unavailable.
    async with async_session_maker() as session, session.begin():
        conn_row = await session.get(WorkspaceConnection, conn_id)
        conn_row.state = "disabled"
    with workspace.scope():
        async with async_session_maker() as session:
            ev_revoked = await commitment_service.resolve_citation(session, task_id)
            assert ev_revoked["is_triage_task"] is True
            assert ev_revoked["citation_status"] == "source_unavailable"

    # Soft-deleting the created task keeps the terminal command immutable (no duplicate task or 2nd link).
    async with async_session_maker() as session, session.begin():
        conn_row = await session.get(WorkspaceConnection, conn_id)
        conn_row.state = "verified"
        t_row = await session.get(Task, task_id)
        t_row.deleted_at = SENT_AT + timedelta(hours=1)
    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            with pytest.raises(TriageTaskError, match="triage_task_deleted"):
                await triage_task_service.approve_proposal(
                    session,
                    thread_id=approved_thread_id,
                    proposal_id=f"proposal:planner_task:{approved_thread_id}",
                )
        async with async_session_maker() as session:
            assert (
                await session.scalar(
                    select(func.count(TaskDecisionLink.task_id)).where(
                        TaskDecisionLink.tenant_id == tenant_id,
                        TaskDecisionLink.task_id == task_id,
                        TaskDecisionLink.source == "command",
                    )
                )
                == 1
            )


async def test_t68_safe_delete_drops_triage_step_and_pauses_task(workspace, monkeypatch):
    """P22-T68 junction: safe delete strips messages.triage, preserves store_groups, and pauses the task."""
    require_isolated_schema()
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)

    conn_id, pin = await _connection(workspace)
    scenario_id = await _create_mail_scenario(workspace, name="Удаляемый почтовый сценарий")
    triage_plan = mail_plan(conn_id, pin)
    triage_plan["steps"].append(
        {
            "name": "triage",
            "operation": "messages.triage",
            "inputs": {"threads": ["save"]},
            "scenario_id": scenario_id,
        }
    )
    triage_plan["trigger"] = {"type": "schedule", "cron": "0 9 * * 1-5", "timezone": "Europe/Moscow"}
    triage_plan["pay_with_own_account"] = True

    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="Почтовый триаж с удаляемым сценарием"))
        published = await api.publish_plan(PlanPublication(plan=triage_plan, expected_version=task.version), task.id)
        # Publishing stores the revision; only arming creates the TaskTrigger row.
        await task_trigger_service.configure(
            task.id,
            revision=published.revision,
            expected_version=published.task_version,
            enabled=True,
        )
        del_result = await scenario_service.delete_scenario_safely(
            scenario_id,
            tenant_id=workspace.tenants[0].id,
            actor_user_id=workspace.user.id,
        )

    assert del_result["deleted"] is True
    assert del_result["paused_tasks"] == 1

    async with async_session_maker() as session:
        assert await session.get(AgentScenario, scenario_id) is None

        t_row = await session.get(Task, task.id)
        assert t_row is not None
        assert t_row.paused_at is not None
        assert t_row.status == "todo"
        assert "удалён" in (t_row.pause_comment_encrypted or "").lower()

        trig = await session.scalar(select(TaskTrigger).where(TaskTrigger.task_id == task.id))
        assert trig is not None
        assert trig.enabled is False
        assert trig.next_due_at is None
        assert trig.revision == 2

        revs = list(
            (
                await session.scalars(
                    select(TaskPlanRevision)
                    .where(TaskPlanRevision.task_id == task.id)
                    .order_by(TaskPlanRevision.revision)
                )
            ).all()
        )
        assert [r.revision for r in revs] == [1, 2]
        detached_plan, detached_methodology = _latest_definition(revs[-1])
        assert [step.operation for step in detached_plan.steps] == [
            "mail.read_headers",
            "mail.group_by_sender",
            "messages.store_groups",
        ]
        assert all(step.scenario_id is None for step in detached_plan.steps)
        assert detached_methodology.get("scenarios") == {}
