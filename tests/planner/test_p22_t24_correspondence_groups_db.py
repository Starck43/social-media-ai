"""Run sender grouping on synthetic connector metadata through the canonical API."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from app.api.v2 import tasks as api
from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION
from app.jobs.dispatcher import _execute_claimed
from app.models import Contact, ContactIdentity, WorkspaceConnection
from app.models.managers.job_manager import JobManager
from app.models.managers.workspace_connection_manager import workspace_connections
from app.models.planner.task_run import TaskRun
from app.schemas.work_tasks import PlanDraft, PlanPublication, ScheduleRequest, WorkTaskCreate
from app.services.communications.ingest import IngestMessageInput, ingest
from app.services.task_run_triggers import task_trigger_service
from app.web.communications import router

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
            "url": f"/communications?thread_id={item.thread.id}",
        }


async def _dispatch(job_id, *, now=None):
    job = await JobManager.claim_job(job_id, now=now)
    assert job is not None
    assert (await _execute_claimed(job))["status"] == "done"


async def _settings(workspace):
    rows, _ = await workspace_connections.list_for_actor(tenant_id=workspace.tenants[0].id, actor_id=workspace.user.id)
    return {row["id"] for row in rows if row["is_active"] and row["state"] == "verified"}


async def _open_receipt(ref, *, available=True):
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="local-test-session")
    app.mount("/static", StaticFiles(directory="app/static"), name="static")
    app.include_router(router)
    app.state.csrf_manager = SimpleNamespace(generate_token=lambda: "test-form-token")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://receipt.test") as client:
        response = await client.get(ref["url"])
    thread_id = ref["url"].split("thread_id=")[1]
    if available:
        assert response.status_code == 200
        assert f'data-inbox-thread-detail="{thread_id}"' in response.text
        assert f'data-unified-message="{ref["id"]}"' in response.text
    else:
        assert response.status_code == 404
        assert f'data-unified-message="{ref["id"]}"' not in response.text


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
    # A social OAuth connection remains eligible in the account catalog.
    # Without a separate history grant it must report zero VK messages and a missing reader.
    async with async_session_maker() as session, session.begin():
        vk = WorkspaceConnection(
            tenant_id=tenant_id,
            owner_user_id=workspace.user.id,
            platform="vk",
            provider_id="vk",
            auth_method="oauth_token",
            schema_version=CATALOG_VERSION,
            label="VK",
            account_key="synthetic-vk",
            config={},
            is_active=True,
            state="verified",
        )
        session.add(vk)
        await session.flush()
        vk_id = vk.id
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
        admitted = await _settings(workspace)
        assert admitted == {mail, tg, vk_id}
        manual = await api.run_task(task.id, "synthetic-correspondence")

    max_id, max_ref = await _ingest_fixture(workspace, "max", "max", "synthetic-max")
    await _dispatch(manual.job_id)

    with workspace.scope():
        result = await api.run_results(manual.run_id)
        assert result["items"] == [
            {"kind": "message_group", "messages": [mail_ref] if selected else [mail_ref, tg_ref]}
        ]
        assert {source["connection_id"] for source in result["sources"]} == ({mail} if selected else {mail, tg, vk_id})
        if not selected:
            assert {source["connection_id"] for source in result["sources"]} == admitted
            assert next(item["count"] for item in result["sources"] if item["connection_id"] == vk_id) == 0
            with permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")):
                await _open_receipt(mail_ref, available=False)
            for reference in result["items"][0]["messages"]:
                await _open_receipt(reference)
        assert {source["refresh"] for source in result["sources"]} == {"reader_required"}
        assert (await api.run_task(task.id, "synthetic-correspondence")).run_id == manual.run_id

    with tenant_scope(tenant_id):
        assert (await task_trigger_service.tick(tenant_id, trigger.next_due_at))["enqueued"] == 1
        assert (await task_trigger_service.tick(tenant_id, trigger.next_due_at))["enqueued"] == 0
    async with async_session_maker() as session:
        scheduled = await session.scalar(select(TaskRun).where(TaskRun.task_id == task.id, TaskRun.id != manual.run_id))
        assert scheduled is not None
    await _dispatch(scheduled.job_id, now=trigger.next_due_at)

    with workspace.scope():
        if not selected:
            refreshed = await api.run_results(scheduled.id)
            assert (
                {item["connection_id"] for item in refreshed["sources"]}
                == await _settings(workspace)
                == {mail, tg, max_id, vk_id}
            )

    async with async_session_maker() as session, session.begin():
        connection = await session.get(WorkspaceConnection, tg)
        connection.is_active = False
    with workspace.scope():
        result = await api.run_results(scheduled.id)
        expected = [{"kind": "message_group", "messages": [mail_ref]}]
        if not selected:
            expected.append({"kind": "message_group", "messages": [max_ref]})
        assert result["items"] == expected
        assert {source["connection_id"] for source in result["sources"]} == (
            {mail} if selected else {mail, max_id, vk_id}
        )
        if not selected:
            assert await _settings(workspace) == {mail, max_id, vk_id}
            await _open_receipt(tg_ref, available=False)
            await _open_receipt(mail_ref)


async def test_detail_stats_exclude_foreign_and_revoked_messages_for_same_contact(workspace):
    from app.api.v1.endpoints.communication import get_communication_thread_detail
    from app.models.communications.message import ContactChannelStat, MessageThread, UnifiedMessage

    tenant = workspace.tenants[0].id
    async with async_session_maker() as db, db.begin():
        contact = Contact(tenant_id=tenant, display_name_encrypted="Shared contact")
        db.add(contact)
        await db.flush()
    mail, allowed = await _ingest_fixture(workspace, "mailru_mail", "email", "a@example.invalid", contact.id)
    foreign, second = await _ingest_fixture(workspace, "gmail", "email", "b@example.invalid", contact.id)
    revoked, third = await _ingest_fixture(workspace, "telegram", "telegram", "telegram-1", contact.id)
    visible_at = datetime.now(timezone.utc) - timedelta(hours=2)
    restricted_at = visible_at + timedelta(hours=1)
    async with async_session_maker() as db, db.begin():
        (await db.get(WorkspaceConnection, foreign)).owner_user_id = workspace.other_user.id
        (await db.get(WorkspaceConnection, revoked)).is_active = False
        for ref in (allowed, second, third):
            message = await db.get(UnifiedMessage, ref["id"])
            message.sent_at = visible_at if message.connection_id == mail else restricted_at
            (await db.get(MessageThread, message.thread_id)).contact_id = contact.id
        # The persisted workspace totals deliberately include the two restricted accounts.
        for channel, count in (("email", 2), ("telegram", 1)):
            db.add(
                ContactChannelStat(
                    tenant_id=tenant,
                    contact_id=contact.id,
                    channel=channel,
                    inbound_count=count,
                    last_inbound_at=restricted_at,
                    last_message_at=restricted_at,
                )
            )
    with workspace.scope():
        detail = await get_communication_thread_detail(int(allowed["url"].split("=")[1]))
        assert [message.id for message in detail.messages] == [allowed["id"]]
        assert detail.messages[0].content_hash is None
        assert [stat.model_dump() for stat in detail.contact_channel_stats] == [
            {
                "channel": "email",
                "inbound_count": 1,
                "outbound_count": 0,
                "last_inbound_at": visible_at,
                "last_outbound_at": None,
                "last_message_at": visible_at,
            }
        ]
