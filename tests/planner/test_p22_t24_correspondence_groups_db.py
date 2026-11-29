"""Run sender grouping on synthetic connector metadata through the canonical API."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.api.v2 import tasks as api
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION
from app.jobs.dispatcher import _execute_claimed
from app.models import Contact, ContactIdentity, WorkspaceConnection
from app.models.managers.job_manager import JobManager
from app.models.planner.task_run import TaskRun
from app.schemas.work_tasks import PlanDraft, PlanPublication, ScheduleRequest, WorkTaskCreate
from app.services.communications.ingest import IngestMessageInput, ingest
from app.services.task_run_triggers import task_trigger_service

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _ingest_fixture(workspace, provider, channel, sender, contact_id=None):
    tenant_id = workspace.tenants[0].id
    async with async_session_maker() as session, session.begin():
        connection = WorkspaceConnection(
            tenant_id=tenant_id,
            owner_user_id=workspace.user.id,
            platform=provider,
            provider_id=provider,
            auth_method="app_password" if channel == "email" else "bot_token",
            schema_version=CATALOG_VERSION,
            label=provider,
            account_key=provider,
            config={},
            is_active=True,
            state="verified",
        )
        session.add(connection)
        await session.flush()
        with workspace.scope():
            item = await ingest(
                session,
                IngestMessageInput(
                    connection_id=connection.id,
                    channel=channel,
                    original_id="synthetic-1",
                    direction="inbound",
                    sent_at=datetime.now(timezone.utc) - timedelta(minutes=1),
                    sender=sender,
                ),
            )
        if contact_id is not None:
            item.message.contact_id = contact_id
            session.add(
                ContactIdentity(
                    tenant_id=tenant_id,
                    contact_id=contact_id,
                    connection_id=connection.id,
                    kind={"email": "email", "telegram": "telegram_id"}[channel],
                    value_encrypted=sender,
                    blind_index=f"{connection.id:064x}",
                    verified=True,
                )
            )
        return connection.id, {
            "id": item.message.id,
            "url": f"/app/communications?thread_id={item.thread.id}",
        }


async def _dispatch(job_id, *, now=None):
    job = await JobManager.claim_job(job_id, now=now)
    assert job is not None
    assert (await _execute_claimed(job))["status"] == "done"


@pytest.mark.parametrize("selected", [False, True], ids=["all-connected", "explicit"])
async def test_connected_sender_groups_are_pinned_and_filtered(workspace, selected):
    tenant_id = workspace.tenants[0].id
    async with async_session_maker() as session, session.begin():
        contact = Contact(tenant_id=tenant_id, display_name_encrypted="Synthetic contact")
        session.add(contact)
        await session.flush()
        contact_id = contact.id

    mail, mail_ref = await _ingest_fixture(workspace, "mailru_mail", "email", "sender@example.invalid", contact_id)
    tg, tg_ref = await _ingest_fixture(workspace, "telegram", "telegram", "synthetic-telegram", contact_id)
    read = {"name": "read", "operation": "messages.read_connected", "parameters": {"max_items": 1}}
    if selected:
        read.update(account_scope="selected", connection_ids=[mail])
    plan = {
        "steps": [read, {"name": "group", "operation": "messages.group_by_sender", "inputs": {"messages": ["read"]}}],
        "trigger": {"type": "schedule", "cron": "0 9 * * *", "timezone": "UTC"},
    }
    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="Group correspondence"))
        assert (await api.preview_plan(PlanDraft(plan=plan), task.id))["runnable"] is True
        published = await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        assert published.task_id == task.id
        trigger = await api.set_schedule(
            ScheduleRequest(enabled=True, revision=published.revision, expected_version=published.task_version), task.id
        )
        manual = await api.run_task(task.id, "synthetic-correspondence")

    max_id, max_ref = await _ingest_fixture(workspace, "max", "max", "synthetic-max")
    await _dispatch(manual.job_id)

    with workspace.scope():
        result = await api.run_results(manual.run_id)
        assert result["items"] == [
            {"kind": "message_group", "messages": [mail_ref] if selected else [mail_ref, tg_ref]}
        ]
        assert {source["connection_id"] for source in result["sources"]} == ({mail} if selected else {mail, tg})
        assert {source["refresh"] for source in result["sources"]} == {"reader_required"}
        assert (await api.run_task(task.id, "synthetic-correspondence")).run_id == manual.run_id

    with tenant_scope(tenant_id):
        assert (await task_trigger_service.tick(tenant_id, trigger.next_due_at))["enqueued"] == 1
        assert (await task_trigger_service.tick(tenant_id, trigger.next_due_at))["enqueued"] == 0
    async with async_session_maker() as session:
        scheduled = await session.scalar(select(TaskRun).where(TaskRun.task_id == task.id, TaskRun.id != manual.run_id))
        assert scheduled is not None
    await _dispatch(scheduled.job_id, now=trigger.next_due_at)

    async with async_session_maker() as session, session.begin():
        connection = await session.get(WorkspaceConnection, tg)
        connection.is_active = False
    with workspace.scope():
        result = await api.run_results(scheduled.id)
        expected = [{"kind": "message_group", "messages": [mail_ref]}]
        if not selected:
            expected.append({"kind": "message_group", "messages": [max_ref]})
        assert result["items"] == expected
        assert {source["connection_id"] for source in result["sources"]} == ({mail} if selected else {mail, max_id})
