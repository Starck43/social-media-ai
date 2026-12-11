"""Digest control center against real PostgreSQL and HTTP/template routes."""

import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.hashing import get_password_hash
from app.core.tenant_context import tenant_scope
from app.main import create_application
from app.models import AgentTask, AIAnalytics, DigestSubscription, DigestSubscriptionBatch, Job, TenantUser, User
from app.models.planner import TaskRun
from app.services.digest import subscriptions
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.types import ActionType
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
CSRF = re.compile(r'name="_csrf" value="([^"]+)"')


@pytest.fixture(autouse=True)
async def expire_audit(workspace):
    yield
    from app.models.managers.action_audit_event_manager import ActionAuditEventManager

    for tenant in workspace.tenants:
        with tenant_scope(tenant.id):
            while await ActionAuditEventManager().delete_expired(now=datetime.now(timezone.utc) + timedelta(days=3660)):
                pass


async def prepare(workspace, sources, *, subscribe=True, title="Digest center task"):
    with workspace.scope():
        task = await task_service.create(CreateTask(title=title))
        revision = await execution_plan_service.publish(task.id, task.version, _vk_collect(sources[0]))
        receipt = await task_run_service.admit_manual(
            task.id, expected_revision=revision.revision, request_key=f"initial:{task.id}"
        )
        async with async_session_maker() as session, session.begin():
            sub = await subscriptions.configure(session, task.id, "day", timezone_name="UTC") if subscribe else None
            sid = sub.id if sub else None
    async with async_session_maker() as session, session.begin():
        row = AIAnalytics(
            tenant_id=workspace.tenants[0].id,
            source_id=sources[0],
            summary_data={"summary": title},
            analysis_fingerprint=f"task:{task.id}",
        )
        session.add(row)
        await session.flush()
        run = await session.get(TaskRun, receipt.run_id)
        run.status = "done"
        run.result = {"artifacts": {"analysis": [{"kind": "analysis", "id": row.id, "source_ids": [sources[0]]}]}}
        await session.delete(await session.get(Job, receipt.job_id))
    return SimpleNamespace(task=task, sid=sid, analysis_id=row.id)


@pytest.fixture
async def client(workspace):
    async with async_session_maker() as session, session.begin():
        stored = await session.get(User, workspace.user.id)
        stored.hashed_password = get_password_hash("synthetic-password")
    async with AsyncClient(
        transport=ASGITransport(app=create_application()), base_url="http://testserver", follow_redirects=True
    ) as client:
        page = await client.get("/web/login")
        response = await client.post(
            "/web/login",
            data={
                "username": workspace.user.username,
                "password": "synthetic-password",
                "_csrf": CSRF.search(page.text)[1],
            },
        )
        assert response.status_code == 200
        page = await client.get("/web/digests")
        token = CSRF.search(page.text)[1]
        response = await client.post(
            "/web/workspaces/select", data={"tenant_id": workspace.tenants[0].id, "_csrf": token}
        )
        assert response.status_code == 200
        yield client


async def token(client):
    response = await client.get("/web/digests")
    assert response.status_code == 200
    return CSRF.search(response.text)[1]


async def test_list_add_toggle_and_period_preserve_receipts(workspace, vk_sources, client):
    prepared = await prepare(workspace, vk_sources, subscribe=False)
    empty = await client.get("/web/digests")
    assert "Рассылок пока нет" in empty.text and prepared.task.title in empty.text
    response = await client.post(
        "/web/digests/subscriptions", data={"task_id": prepared.task.id, "period": "week", "_csrf": await token(client)}
    )
    assert response.status_code == 200 and "по понедельникам в 09:00" in response.text
    async with async_session_maker() as session, session.begin():
        sub = await session.scalar(select(DigestSubscription).where(DigestSubscription.task_id == prepared.task.id))
        sid, schedule_id = sub.id, sub.schedule_id
        sub.last_analysis_id = prepared.analysis_id
        sub.last_sent_at = datetime.now(timezone.utc)
        session.add(
            DigestSubscriptionBatch(
                tenant_id=workspace.tenants[0].id,
                subscription_id=sid,
                period_start=datetime.now().date(),
                period_end=datetime.now().date(),
                analysis_ids=[prepared.analysis_id],
                status="sent",
            )
        )
    response = await client.post(
        f"/web/digests/subscriptions/{sid}/toggle", data={"enabled": "0", "_csrf": await token(client)}
    )
    assert response.status_code == 200 and "Выключена" in response.text
    response = await client.post(
        f"/web/digests/subscriptions/{sid}/edit", data={"period": "month", "_csrf": await token(client)}
    )
    assert response.status_code == 200 and "1-го числа в 09:00" in response.text
    async with async_session_maker() as session:
        sub = await session.get(DigestSubscription, sid)
        schedule = await session.get(AgentTask, schedule_id)
        assert sub.period == "month" and not sub.is_active
        assert sub.last_analysis_id == prepared.analysis_id and sub.last_sent_at
        assert schedule.cron_expr == subscriptions.PRESETS["month"] and schedule.next_run_at is None
        assert (
            len(
                list(
                    await session.scalars(
                        select(DigestSubscriptionBatch).where(DigestSubscriptionBatch.subscription_id == sid)
                    )
                )
            )
            == 1
        )
    response = await client.post(
        f"/web/digests/subscriptions/{sid}/toggle", data={"enabled": "1", "_csrf": await token(client)}
    )
    assert response.status_code == 200 and "Активна" in response.text
    preview = await client.get(f"/web/digests/preview?subscription_id={sid}")
    assert "Нет новых доступных анализов" in preview.text


async def test_preview_and_send_are_task_scoped_and_queue_is_coalesced(workspace, vk_sources, client, monkeypatch):
    own = await prepare(workspace, vk_sources, title="Included analysis")
    other = await prepare(workspace, vk_sources, title="Excluded analysis")
    response = await client.get(f"/web/digests/preview?subscription_id={own.sid}")
    assert response.status_code == 200
    from bs4 import BeautifulSoup

    preview = (
        BeautifulSoup(response.text, "html.parser").find("section", attrs={"aria-label": "Предпросмотр"}).get_text()
    )
    assert "Included analysis" in preview and "Excluded analysis" not in preview
    for _ in range(2):
        response = await client.post(
            "/web/digests/send-now",
            data={
                "subscription_id": own.sid,
                "tenant_id": workspace.tenants[0].id + 100_000,
                "_csrf": await token(client),
            },
        )
        assert response.status_code == 200
    async with async_session_maker() as session:
        own_sub = await session.get(DigestSubscription, own.sid)
        jobs = list(await session.scalars(select(Job).where(Job.tenant_id == workspace.tenants[0].id)))
        assert len(jobs) == 1 and jobs[0].agent_task_id == own_sub.schedule_id
        assert jobs[0].job_type == subscriptions.JOB_TYPE and jobs[0].initiated_by_user_id == workspace.user.id
        assert own_sub.last_sent_at is None
        assert not list(await session.scalars(select(DigestSubscriptionBatch)))
    # Exercise the actual queued subscription worker; only paid/transport boundaries are doubled.
    from unittest.mock import AsyncMock

    from app.channels import registry
    from app.jobs.dispatcher import _execute_claimed
    from app.models import TenantChannel
    from app.models.managers.job_manager import JobManager
    from app.services.digest import builder

    async with async_session_maker() as session, session.begin():
        session.add(
            TenantChannel(
                tenant_id=workspace.tenants[0].id,
                channel="telegram",
                chat_id="p22-t56-synthetic",
                is_active=True,
                is_digest_target=True,
            )
        )
    send = AsyncMock(return_value={"outcome": "sent", "message_id": "p22-t56-synthetic-message"})
    channel = SimpleNamespace(send_part=send)
    monkeypatch.setattr(registry, "get_channel", lambda name: channel if name == "telegram" else None)
    summarize = AsyncMock(return_value=(None, {"cost": None}))
    monkeypatch.setattr(builder, "_summarize", summarize)
    claimed = await JobManager.claim_job(jobs[0].id)
    assert claimed is not None
    await _execute_claimed(claimed)
    send.assert_awaited_once()
    summarize.assert_awaited_once()
    assert send.await_args.args[0] == "p22-t56-synthetic"
    assert "Included analysis" in send.await_args.args[1] and "Excluded analysis" not in send.await_args.args[1]
    async with async_session_maker() as session:
        own_sub = await session.get(DigestSubscription, own.sid)
        other_sub = await session.get(DigestSubscription, other.sid)
        assert own_sub.last_sent_at is not None and own_sub.last_analysis_id == own.analysis_id
        assert other_sub.last_sent_at is None
        batches = list(await session.scalars(select(DigestSubscriptionBatch)))
        assert len(batches) == 1 and batches[0].analysis_ids == [own.analysis_id] and batches[0].status == "sent"


async def test_foreign_workspace_subscription_is_hidden_and_refused(workspace, vk_sources, client):
    prepared = await prepare(workspace, vk_sources)
    csrf = await token(client)
    response = await client.post("/web/workspaces/select", data={"tenant_id": workspace.tenants[1].id, "_csrf": csrf})
    assert response.status_code == 200
    page = await client.get("/web/digests")
    assert prepared.task.title not in page.text
    for method, path, data in [
        ("GET", f"/web/digests/preview?subscription_id={prepared.sid}", None),
        ("POST", f"/web/digests/subscriptions/{prepared.sid}/toggle", {"enabled": "0"}),
        ("POST", f"/web/digests/subscriptions/{prepared.sid}/edit", {"period": "month"}),
        ("POST", "/web/digests/send-now", {"subscription_id": prepared.sid}),
        ("POST", "/web/digests/subscriptions", {"task_id": prepared.task.id, "period": "week"}),
    ]:
        response = await client.request(method, path, data={**data, "_csrf": await token(client)} if data else None)
        assert response.status_code == 404


async def test_create_permission_revoked_but_view_remains(workspace, vk_sources):
    prepared = await prepare(workspace, vk_sources)
    from fastapi import HTTPException

    from app.web.digests import _identity

    with workspace.scope(grants=workspace_grants("owner") - {("digestrun", ActionType.VIEW)}):
        async with async_session_maker() as session:
            with pytest.raises(HTTPException) as error:
                await _identity(session)
            assert error.value.status_code == 403
    with workspace.scope(grants=workspace_grants("owner") - {("digestrun", ActionType.CREATE)}):
        async with async_session_maker() as session, session.begin():
            with pytest.raises(PermissionError):
                await subscriptions.configure(session, prepared.task.id, "month", timezone_name="UTC")


async def test_no_result_task_and_duplicate_subscription_are_refused(workspace, vk_sources, client):
    with workspace.scope():
        empty = await task_service.create(CreateTask(title="No results task"))
    response = await client.post(
        "/web/digests/subscriptions", data={"task_id": empty.id, "period": "day", "_csrf": await token(client)}
    )
    assert response.status_code == 422
    prepared = await prepare(workspace, vk_sources)
    response = await client.post(
        "/web/digests/subscriptions", data={"task_id": prepared.task.id, "period": "day", "_csrf": await token(client)}
    )
    assert response.status_code == 409
    response = await client.post(
        f"/web/digests/subscriptions/{prepared.sid}/toggle", data={"enabled": "0", "_csrf": "bad-token"}
    )
    assert response.status_code == 403


async def test_view_without_create_can_pause_but_cannot_resume_edit_add_or_send(workspace, vk_sources, client):
    prepared = await prepare(workspace, vk_sources)
    from app.models import WorkspaceRole

    async with async_session_maker() as session, session.begin():
        manager = await session.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "manager"))
        member = await session.scalar(
            select(TenantUser).where(
                TenantUser.tenant_id == workspace.tenants[0].id, TenantUser.user_id == workspace.user.id
            )
        )
        member.role_id = manager
    page = await client.get("/web/digests")
    assert page.status_code == 200 and prepared.task.title in page.text and "digestrun.create" in page.text
    edited = await client.post(
        f"/web/digests/subscriptions/{prepared.sid}/edit",
        data={"period": "month", "_csrf": await token(client)},
    )
    assert edited.status_code == 403
    refused = await client.post(
        "/web/digests/send-now",
        data={"subscription_id": prepared.sid, "_csrf": await token(client)},
        follow_redirects=False,
    )
    assert refused.status_code == 302 and refused.headers["location"] == "/digests"
    assert "Недостаточно прав для этого действия" in (await client.get("/digests")).text
    response = await client.post(
        f"/web/digests/subscriptions/{prepared.sid}/toggle", data={"enabled": "0", "_csrf": await token(client)}
    )
    assert response.status_code == 200 and "Выключена" in response.text
    response = await client.post(
        f"/web/digests/subscriptions/{prepared.sid}/toggle", data={"enabled": "1", "_csrf": await token(client)}
    )
    assert response.status_code == 403
    async with async_session_maker() as session:
        stored = await session.get(DigestSubscription, prepared.sid)
        assert not stored.is_active and stored.period == "day"
        assert list(await session.scalars(select(Job))) == []


async def test_card_and_results_linkage_including_task_without_subscription(workspace, vk_sources, client):
    from bs4 import BeautifulSoup

    prepared = await prepare(workspace, vk_sources, subscribe=False)
    page = await client.get(f"/web/tasks/{prepared.task.id}")
    assert page.status_code == 200
    line = BeautifulSoup(page.text, "html.parser").select_one("[data-task-digest-link]")
    assert line is not None and "Включить рассылку" in line.get_text()
    assert line.find("a")["href"] == "/web/digests"
    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            subscription = await subscriptions.configure(session, prepared.task.id, "day", timezone_name="UTC")
            subscription.last_sent_at = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    for path in [f"/web/tasks/{prepared.task.id}", f"/web/tasks/{prepared.task.id}/results?partial=1"]:
        page = await client.get(path)
        assert page.status_code == 200
        line = BeautifulSoup(page.text, "html.parser").select_one("[data-task-digest-link]")
        assert line is not None and "ежедневно" in line.get_text() and "Последняя доставка" in line.get_text()
        assert "Отключить рассылку" in line.get_text()
        assert line.find("form")["action"] == f"/web/digests/subscriptions/{subscription.id}/toggle"


async def test_failed_history_is_task_scoped_and_hides_revoked_evidence(workspace, vk_sources, client):
    prepared = await prepare(workspace, vk_sources)
    from app.models import Source

    async with async_session_maker() as session, session.begin():
        session.add(
            DigestSubscriptionBatch(
                tenant_id=workspace.tenants[0].id,
                subscription_id=prepared.sid,
                period_start=datetime.now().date(),
                period_end=datetime.now().date(),
                analysis_ids=[prepared.analysis_id],
                status="failed",
                error="synthetic-delivery-failure",
            )
        )
    page = await client.get("/web/digests")
    assert "synthetic-delivery-failure" in page.text
    async with async_session_maker() as session, session.begin():
        source = await session.get(Source, vk_sources[0])
        source.is_active = False
    page = await client.get("/web/digests")
    assert page.status_code == 200 and "synthetic-delivery-failure" not in page.text


async def test_same_workspace_private_task_is_hidden_from_another_member(workspace, vk_sources, client):
    prepared = await prepare(workspace, vk_sources)
    async with async_session_maker() as session, session.begin():
        other = await session.get(User, workspace.other_user.id)
        other.hashed_password = get_password_hash("synthetic-other-password")
    response = await client.post(
        "/web/login",
        data={
            "username": workspace.other_user.username,
            "password": "synthetic-other-password",
            "_csrf": await token(client),
        },
    )
    assert response.status_code == 200
    page = await client.get("/web/digests")
    assert page.status_code == 200 and prepared.task.title not in page.text
    response = await client.get(f"/web/digests/preview?subscription_id={prepared.sid}")
    assert response.status_code == 404
    response = await client.post(
        f"/web/digests/subscriptions/{prepared.sid}/toggle", data={"enabled": "0", "_csrf": await token(client)}
    )
    assert response.status_code == 403
    async with async_session_maker() as session:
        assert (await session.get(DigestSubscription, prepared.sid)).is_active
