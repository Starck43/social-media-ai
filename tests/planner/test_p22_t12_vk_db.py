"""Run metadata-only VK correspondence through the canonical worker and inbox."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.api.v2 import tasks as api
from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.integrations.catalog import CATALOG_VERSION
from app.jobs.dispatcher import _execute_claimed
from app.models import WorkspaceConnection
from app.models.communications.message import MessageThread, UnifiedMessage
from app.models.managers.job_manager import JobManager
from app.models.planner.task_run import TaskRun
from app.schemas.work_tasks import PlanPublication, WorkTaskCreate
from app.services.communications.commitments import CommitmentService, CommitmentSourceUnavailable
from app.services.communications.inbox import InboxItemUnavailable, get_thread_detail, list_inbox_threads
from app.services.communications.vk_history import VKHistoryItem, vk_history_reader_scope

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _vk_connection(workspace, *, authorized):
    grant = str(uuid4())
    account = f"synthetic-{grant}"
    async with async_session_maker() as session, session.begin():
        connection = WorkspaceConnection(
            tenant_id=workspace.tenants[0].id,
            owner_user_id=workspace.user.id,
            platform="vk",
            provider_id="vk",
            auth_method="history_metadata" if authorized else "oauth_token",
            schema_version=CATALOG_VERSION,
            label="Synthetic VK",
            account_key=account,
            config={"vk_history": {"account_key": account, "owner_user_id": workspace.user.id, "grant_id": grant}},
            state="verified",
            is_active=True,
        )
        session.add(connection)
        await session.flush()
        return connection.id, grant, account


async def _dispatch(receipt):
    job = await JobManager.claim_job(receipt.job_id)
    assert job is not None
    outcome = await _execute_claimed(job)
    assert outcome["status"] == "done"
    async with async_session_maker() as session:
        return (await session.get(TaskRun, receipt.run_id)).result


async def test_vk_history_opt_in_replay_and_live_inbox_visibility(workspace):
    tenant_id = workspace.tenants[0].id
    vk_id, grant, account = await _vk_connection(workspace, authorized=True)
    social_id, _, _ = await _vk_connection(workspace, authorized=False)
    plan = {
        "steps": [
            {
                "name": "read",
                "operation": "messages.read_connected",
                "account_scope": "selected",
                "connection_ids": [vk_id, social_id],
                "parameters": {"window": {"type": "rolling", "days": 2}},
            },
            {"name": "group", "operation": "messages.group_by_sender", "inputs": {"messages": ["read"]}},
        ]
    }
    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="Synthetic VK history"))
        await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        missing = await api.run_task(task.id, "vk-without-reader")

    assert (await _dispatch(missing))["coverage"] == "partial"
    with workspace.scope():
        missing_result = await api.run_results(missing.run_id)
        assert missing_result["items"] == []
        assert {(item["connection_id"], item["count"], item["refresh"]) for item in missing_result["sources"]} == {
            (vk_id, 0, "reader_required"),
            (social_id, 0, "reader_required"),
        }
        receipt = await api.run_task(task.id, "vk-with-reader")

    calls = []
    sent = datetime.now(timezone.utc) - timedelta(minutes=2)
    first = VKHistoryItem(peer_id=73, message_id=1, sender_id=73, sent_at=sent, outgoing=False)
    second = VKHistoryItem(peer_id=73, message_id=2, sender_id=73, sent_at=sent, outgoing=False)

    async def read(**scope):
        calls.append(scope)
        assert scope["tenant_id"] == tenant_id
        assert scope["actor_id"] == workspace.user.id
        assert scope["connection_id"] == vk_id
        assert scope["grant_id"] == grant
        assert scope["start"] <= sent <= scope["end"]
        assert scope["limit"] == 1000
        return [second, first, second] if len(calls) == 1 else [first, second]

    with vk_history_reader_scope(read):
        assert (await _dispatch(receipt))["coverage"] == "partial"
        with workspace.scope():
            current = await api.run_results(receipt.run_id)
            assert {(item["connection_id"], item["count"], item["refresh"]) for item in current["sources"]} == {
                (vk_id, 2, "refreshed"),
                (social_id, 0, "reader_required"),
            }
            assert len(current["items"]) == 1
            links = current["items"][0]["messages"]
            assert len(links) == 2
            assert links[0]["id"] < links[1]["id"]
            assert links[0]["url"] == links[1]["url"]
            thread_id = int(links[0]["url"].split("=")[1])
            assert (await api.run_task(task.id, "vk-with-reader")).run_id == receipt.run_id
            replay = await api.run_task(task.id, "vk-history-replay")
        await _dispatch(replay)
    assert len(calls) == 2

    with workspace.scope():
        assert (await api.run_results(replay.run_id))["items"] == current["items"]
        async with async_session_maker() as session:
            detail = await get_thread_detail(session, thread_id=thread_id)
            assert detail["thread"]["channel"] == "vk"
            assert detail["thread"]["message_count"] == 2
            assert detail["thread"]["contact_id"] is None
            assert [item["id"] for item in detail["messages"]] == [item["id"] for item in links]
            assert {item["original_url"] for item in detail["messages"]} == {"https://vk.com/im?sel=73"}
            assert all(item["content_hash"] is None and item["subject"] is None for item in detail["messages"])
            assert (
                await session.scalar(select(func.count(MessageThread.id)).where(MessageThread.tenant_id == tenant_id))
            ) == 1
            assert (
                await session.scalar(select(func.count(UnifiedMessage.id)).where(UnifiedMessage.tenant_id == tenant_id))
            ) == 2
            assert len((await list_inbox_threads(session, channel="vk"))["items"]) == 1
        with permission_scope(workspace.other_user, member_grants=workspace_grants("owner")):
            async with async_session_maker() as session:
                assert (await list_inbox_threads(session, channel="vk"))["items"] == []
                with pytest.raises(InboxItemUnavailable):
                    await get_thread_detail(session, thread_id=thread_id)
                with pytest.raises(CommitmentSourceUnavailable, match="source_message_unavailable"):
                    await CommitmentService()._load_source_for_proposal(
                        session, tenant_id=tenant_id, source_kind="message", source_id=links[0]["id"]
                    )
        pending = await api.run_task(task.id, "vk-grant-revoked-after-admission")

        # A second launch on the pending task would be skipped as an active run.
        other = await api.create_task(WorkTaskCreate(title="Independent refresh"))
        await api.publish_plan(PlanPublication(plan=plan, expected_version=other.version), other.id)
        racing = await api.run_task(other.id, "vk-grant-revoked-during-refresh")

    async def rotate(**scope):
        async with async_session_maker() as session, session.begin():
            connection = await session.get(WorkspaceConnection, vk_id)
            connection.config = {
                "vk_history": {"account_key": account, "owner_user_id": workspace.user.id, "grant_id": str(uuid4())}
            }
        return [VKHistoryItem(peer_id=73, message_id=3, sender_id=73, sent_at=sent, outgoing=False)]

    with vk_history_reader_scope(rotate):
        result = await _dispatch(racing)
        assert {"connection_id": vk_id, "status": "unavailable", "count": 0} in result["steps"]["read"]["sources"]
    async with async_session_maker() as session:
        assert (
            await session.scalar(select(func.count(UnifiedMessage.id)).where(UnifiedMessage.tenant_id == tenant_id))
            == 2
        )
    with vk_history_reader_scope(read):
        assert (await _dispatch(pending))["coverage"] == "partial"
    assert len(calls) == 2
    async with async_session_maker() as session:
        run = await session.get(TaskRun, pending.run_id)
        assert {"connection_id": vk_id, "status": "unavailable", "count": 0} in run.result["steps"]["read"]["sources"]
    with workspace.scope():
        assert (await api.run_results(replay.run_id))["items"] == []
        async with async_session_maker() as session:
            assert (await list_inbox_threads(session, channel="vk"))["items"] == []
            with pytest.raises(InboxItemUnavailable):
                await get_thread_detail(session, thread_id=thread_id)
