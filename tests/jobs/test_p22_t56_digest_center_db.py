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
from app.models import (
    AgentTask,
    AIAnalytics,
    DigestSubscription,
    DigestSubscriptionBatch,
    Job,
    Tenant,
    TenantUser,
    User,
)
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
    from app.models import DigestRun, TenantChannel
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
    summarize = AsyncMock(return_value=(None, {"cost": 0.0125}))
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

        batch_id, run_id = batches[0].id, batches[0].run_id
        run = await session.get(DigestRun, run_id)
        first_result = run.delivery_state
        assert run.llm_cost == 0.0125 and first_result
        assert own_sub.native_epoch is None and own_sub.creator_id == workspace.user.id
        first_job = await session.get(Job, jobs[0].id)
        first_window_time = first_job.created_at

    # A second manual request after completion uses the same period even across
    # a wall-clock boundary in the test runner. It must not rebuild or resend.
    response = await client.post(
        "/web/digests/send-now", data={"subscription_id": own.sid, "_csrf": await token(client)}
    )
    assert response.status_code == 200
    async with async_session_maker() as session, session.begin():
        job = await session.scalar(
            select(Job).filter_by(
                tenant_id=workspace.tenants[0].id,
                agent_task_id=own_sub.schedule_id,
                status="pending",
            )
        )
        assert job is not None and job.initiated_by_user_id == workspace.user.id
        job.created_at = first_window_time
        replay_id = job.id
    claimed = await JobManager.claim_job(replay_id)
    assert claimed is not None
    replay = await _execute_claimed(claimed)
    assert replay["result"] == {"status": "sent", "batch_id": batch_id}
    send.assert_awaited_once()
    summarize.assert_awaited_once()
    async with async_session_maker() as session:
        run = await session.get(DigestRun, run_id)
        assert run.llm_cost == 0.0125 and run.delivery_state == first_result
        assert len(list(await session.scalars(select(DigestRun).filter_by(tenant_id=workspace.tenants[0].id)))) == 1
    page = BeautifulSoup((await client.get("/web/digests")).text, "html.parser")
    # The persisted legacy delivery succeeded, but the batch is not historical
    # actor proof. The new read model must not disclose its outcome or timing.
    assert "Нет подтверждённых данных" in page.select_one(f"#subscription-{own.sid} [data-digest-outcome]").get_text()
    assert "Нет подтверждённых данных" in page.select_one(f"#subscription-{other.sid} [data-digest-outcome]").get_text()


async def test_native_dormant_subscription_status_does_not_admit_work(workspace, vk_sources, client, monkeypatch):
    from bs4 import BeautifulSoup

    from app.core.config import settings
    from app.jobs.dispatcher import _execute_claimed
    from app.models.managers.job_manager import JobManager
    from app.services.digest.native_subscriptions import admit_due_subscription

    prepared = await prepare(workspace, vk_sources)
    due = datetime(2026, 12, 14, 6, tzinfo=timezone.utc)
    async with async_session_maker() as session, session.begin():
        sub = await session.get(DigestSubscription, prepared.sid)
        alias = await session.get(AgentTask, sub.schedule_id)
        # ORM lookups can autoflush; resolve all fixture rows before writing a cursor.
        analysis = await session.get(AIAnalytics, prepared.analysis_id)
        tenant = await session.get(Tenant, sub.tenant_id)
        zone = "Europe/Kirov"
        sub.native_epoch, sub.native_due_at, sub.native_timezone = "disposable-read-status", due, zone
        analysis.created_at = due + timedelta(days=1)
        tenant.timezone = zone
        alias.is_active = False
        alias.next_run_at = None
    response = await client.get("/web/digests")
    assert response.status_code == 200
    card = BeautifulSoup(response.text, "html.parser").select_one(f"#subscription-{prepared.sid}")
    assert card and "Автоотправка не запущена" in card.get_text()
    assert "не запланирована" in card.select_one("[data-digest-next]").get_text()
    assert card.select_one('form[action$="/send-now"] button').has_attr("disabled")
    async with async_session_maker() as session:
        sub = await session.get(DigestSubscription, prepared.sid)
        assert sub.native_last_job_id is None
        assert not list(await session.scalars(select(Job).filter_by(tenant_id=workspace.tenants[0].id)))

    # Exercise the real native receipt and exact Job proof only after the
    # read-only GET assertion. The synthetic analysis is after the boundary,
    # so this is a completed empty occurrence with no model or transport.
    with monkeypatch.context() as opt_in:
        opt_in.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", True)
        with workspace.scope():
            job_id = await admit_due_subscription(prepared.sid, due, now=due + timedelta(minutes=3))
        assert job_id is not None
        job = await JobManager.claim_job(job_id, now=due + timedelta(minutes=4))
        assert job is not None
        executed = await _execute_claimed(job)
        assert executed["result"]["status"] == "skipped"
    page = BeautifulSoup((await client.get("/web/digests")).text, "html.parser")
    assert "Нет новых результатов" in page.select_one(f"#subscription-{prepared.sid} [data-digest-outcome]").get_text()


async def test_manual_send_refuses_staged_native_but_keeps_legacy_admission(workspace, vk_sources, client, monkeypatch):
    from app.core.config import settings

    staged = await prepare(workspace, vk_sources, title="Staged digest")
    legacy = await prepare(workspace, vk_sources, title="Legacy manual digest")
    tenant_id = workspace.tenants[0].id
    due = datetime(2026, 12, 14, 9, tzinfo=timezone.utc)
    async with async_session_maker() as session, session.begin():
        native = await session.get(DigestSubscription, staged.sid)
        alias = await session.get(AgentTask, native.schedule_id)
        ordinary = await session.get(DigestSubscription, legacy.sid)
        legacy_alias_id = ordinary.schedule_id
        native.native_epoch, native.native_due_at, native.native_timezone = "synthetic-manual-refusal", due, "UTC"
        alias.is_active, alias.next_run_at = False, None

    # Same authenticated, CSRF-protected request regardless of runtime opt-in.
    for flag in (False, True):
        monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", flag)
        refused = await client.post(
            "/web/digests/send-now",
            data={"subscription_id": staged.sid, "_csrf": await token(client)},
            follow_redirects=False,
        )
        assert refused.status_code == 409
        assert refused.json() == {"detail": "Для этой подписки ручная отправка пока недоступна."}
    async with async_session_maker() as session:
        native = await session.get(DigestSubscription, staged.sid)
        assert (native.native_epoch, native.native_due_at, native.native_last_job_id) == (
            "synthetic-manual-refusal",
            due,
            None,
        )
        assert not list(await session.scalars(select(Job).filter_by(tenant_id=tenant_id)))

    for _ in range(2):
        admitted = await client.post(
            "/web/digests/send-now",
            data={"subscription_id": legacy.sid, "_csrf": await token(client)},
            follow_redirects=False,
        )
        assert admitted.status_code == 303 and admitted.headers["location"] == "/digests"
    async with async_session_maker() as session:
        jobs = list(await session.scalars(select(Job).filter_by(tenant_id=tenant_id)))
        assert len(jobs) == 1
        assert (jobs[0].job_type, jobs[0].agent_task_id, jobs[0].initiated_by_user_id) == (
            subscriptions.JOB_TYPE,
            legacy_alias_id,
            workspace.user.id,
        )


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
