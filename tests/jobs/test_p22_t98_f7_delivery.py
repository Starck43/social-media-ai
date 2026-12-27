"""Canonical digest delivery on contracted PostgreSQL. No historical schedule fixtures."""

import asyncio
import importlib
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, update

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.hashing import get_password_hash
from app.core.tenant_context import TenantContextError, tenant_scope
from app.jobs.dispatcher import _execute_claimed
from app.jobs.lifecycle import cleanup_terminal_job_history
from app.main import create_application
from app.models import (
    AIAnalytics,
    DigestRun,
    DigestSubscription,
    DigestSubscriptionBatch,
    Job,
    PersonalBillingAccount,
    Tenant,
    TenantChannel,
    User,
)
from app.models.managers.job_manager import JobManager
from app.models.notifications.digest_subscription import DigestDeliveryReceipt as Receipt
from app.models.planner import Task, TaskRun
from app.services.commands.task_deletion import task_deletion_service
from app.services.digest import canonical_delivery as module
from app.services.digest.delivery_outcomes import DeliveryFailure
from app.services.digest.job_delivery import _owned_job
from app.services.digest.snapshot_factory import create_snapshot_in_session, lock_digest_schedule
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
CSRF = re.compile(r'name="_csrf" value="([^"]+)"')
CONFIRM = re.compile(r'name="confirmation" value="([^"]+)"')


@pytest.fixture
async def prepared(workspace, vk_sources, monkeypatch, request):
    from app.channels import registry
    from app.models.managers.action_audit_event_manager import ActionAuditEventManager
    from app.services.digest import builder

    send = AsyncMock(return_value={"outcome": "sent", "message_id": "synthetic"})
    summary = AsyncMock(return_value=(None, {"cost": None}))
    monkeypatch.setattr(
        registry, "get_channel", lambda name: SimpleNamespace(send_part=send) if name == "telegram" else None
    )
    monkeypatch.setattr(builder, "_summarize", summary)
    monkeypatch.setattr(settings, "DIGEST_CANONICAL_DELIVERY_ENABLED", True)
    tenant = workspace.tenants[0].id
    actor = workspace.user.id
    try:
        with workspace.scope():
            task = await task_service.create(CreateTask(title="Digest task"))
            revision = await execution_plan_service.publish(task.id, task.version, _vk_collect(vk_sources[0]))
            admitted = await task_run_service.admit_manual(
                task.id, expected_revision=revision.revision, request_key="initial"
            )
            async with async_session_maker() as db, db.begin():
                run = await db.get(TaskRun, admitted.run_id)
                run.status = "done"
                await db.delete(await db.get(Job, admitted.job_id))
                row = AIAnalytics(
                    tenant_id=tenant,
                    source_id=vk_sources[0],
                    analysis_fingerprint="f7-1",
                    summary_data={"summary": "Synthetic preview"},
                )
                channel = TenantChannel(
                    tenant_id=tenant, channel="telegram", chat_id="f7-synthetic", is_digest_target=True
                )
                account = PersonalBillingAccount(
                    user_id=actor,
                    daily_limit_usd=1,
                    configured_at=datetime.now(timezone.utc),
                    policy_version="personal-daily-cap-v1",
                )
                db.add_all([row, channel, account])
                await db.flush()
                run.result = {
                    "artifacts": {"analyze": [{"kind": "analysis", "id": row.id, "source_ids": [vk_sources[0]]}]}
                }
                (await db.get(Tenant, tenant)).timezone = "Europe/Kirov"
            sub = None
            if getattr(request, "param", True):
                async with async_session_maker() as db, db.begin():
                    review = await module.review_subscription(db, task.id, "day")
                async with async_session_maker() as db, db.begin():
                    sub = await module.authorize_subscription(db, task.id, "day", confirmation=review["confirmation"])
        yield SimpleNamespace(
            sid=sub.id if sub else None,
            task=task.id,
            tenant=tenant,
            due=sub.native_due_at if sub else None,
            send=send,
            account=account.id,
            channel=channel.id,
            analysis=row.id,
            run=admitted.run_id,
        )
    finally:
        summary.assert_not_awaited()
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(PersonalBillingAccount).filter_by(user_id=actor))
        with tenant_scope(tenant):
            while await ActionAuditEventManager().delete_expired(now=datetime.now(timezone.utc) + timedelta(days=3660)):
                pass


async def request(data, action="preview", confirmation=None):
    async with async_session_maker() as db, db.begin():
        return await module.send_now(db, data.sid, action=action, confirmation=confirmation)


async def admit(data):
    view = await request(data)
    assert view["status"] == "preview" and "Synthetic preview" in view["content"]
    return await request(data, "confirm", view["confirmation"])


async def dispatch(data):
    async with async_session_maker() as db:
        job_id = (await db.get(DigestSubscription, data.sid)).native_last_job_id
    job = await JobManager.claim_job(job_id, now=data.due + timedelta(hours=19))
    assert job and job.agent_task_id is None and job.payload == {}
    return await _execute_claimed(job)


@pytest.mark.parametrize("prepared", [False], indirect=True)
async def test_web_confirm_cancel_and_schedule(workspace, prepared, monkeypatch):
    d = prepared
    async with async_session_maker() as db, db.begin():
        (await db.get(User, workspace.user.id)).hashed_password = get_password_hash("synthetic-password")
    async with AsyncClient(
        transport=ASGITransport(app=create_application()), base_url="http://testserver", follow_redirects=True
    ) as client:
        page = await client.get("/web/login")
        page = await client.post(
            "/web/login",
            data={
                "username": workspace.user.username,
                "password": "synthetic-password",
                "_csrf": CSRF.search(page.text)[1],
            },
        )
        assert page.status_code == 200
        page = await client.get("/web/digests")
        page = await client.post(
            "/web/workspaces/select", data={"tenant_id": d.tenant, "_csrf": CSRF.search(page.text)[1]}
        )
        page = await client.get("/web/digests")
        assert "Проверить настройки" in page.text
        enrollment = {"_csrf": CSRF.search(page.text)[1], "task_id": d.task, "period": "day"}
        path = "/web/digests/subscriptions/canonical"
        assert (await client.post("/web/digests/subscriptions", data=enrollment)).status_code == 409
        assert (await client.post(path, data=dict(enrollment, action="confirm"))).status_code == 409
        review = await client.post(path, data=dict(enrollment, action="review"))
        assert "Подтвердить подписку" in review.text and "f7-synthetic" in review.text
        confirmed = dict(enrollment, action="confirm", confirmation=CONFIRM.search(review.text)[1])
        assert (await client.post(path, data=dict(confirmed, period="month"))).status_code == 409
        page = await client.post(path, data=confirmed)
        assert (await client.post(path, data=confirmed)).status_code == 409
        async with async_session_maker() as db:
            sub = await db.scalar(select(DigestSubscription).filter_by(task_id=d.task))
            d.sid, d.due = sub.id, sub.native_due_at
        assert "Отправить сейчас" in page.text
        for enabled in (True, False):
            with monkeypatch.context() as m:
                m.setattr(settings, "DIGEST_CANONICAL_DELIVERY_ENABLED", enabled)
                old = await client.get(f"/web/digests/preview?subscription_id={d.sid}")
                assert old.status_code == 404 and "Synthetic preview" not in old.text
                assert f"/web/digests/preview?subscription_id={d.sid}" not in (await client.get("/web/digests")).text
        await browser_preview(client, d.sid)
        form = {"_csrf": CSRF.search(page.text)[1], "subscription_id": d.sid}

        async def post(**fields):
            return await client.post("/web/digests/send-now", data={**form, **fields})

        with monkeypatch.context() as m:
            m.setattr(settings, "DIGEST_CANONICAL_DELIVERY_ENABLED", False)
            assert (await post()).status_code == 409
        assert (await post(action="confirm")).status_code == 409
        view = await post()
        assert "Synthetic preview" in view.text and "Подтвердить отправку" in view.text
        async with async_session_maker() as db:
            assert not await db.scalar(select(Receipt.job_id).filter_by(subscription_id=d.sid))
        token = CONFIRM.search(view.text)[1]
        pending = await post(action="confirm", confirmation=token)
        assert "Отменить отправку" in pending.text
        assert "В очереди" in (await post(action="confirm", confirmation=token)).text
        cancelled = await post(action="cancel", confirmation=CONFIRM.search(pending.text)[1])
        assert "Ранняя отправка отменена" in cancelled.text
        assert "Ранняя отправка отменена" in (await post(action="confirm", confirmation=token)).text
    with workspace.scope():
        assert (await dispatch(d))["status"] == "failed"
        d.send.assert_not_awaited()
        assert (await module.tick(d.due))["enqueued"] == 1
        assert (await dispatch(d))["status"] == "done"
        d.send.assert_awaited_once()


async def test_scheduler_race_late_worker_and_pruning(workspace, prepared, vk_sources):
    d = prepared
    with workspace.scope():
        view = await request(d)
        token = view["confirmation"]
        results = await asyncio.gather(request(d, "confirm", token), module.tick(d.due), request(d, "confirm", token))
        assert sum(result.get("enqueued", 0) for result in results) == 1
        assert (await dispatch(d))["status"] == "done"
        d.send.assert_awaited_once()
        assert d.send.await_args.args[1] == view["content"]
        next_due = d.due + timedelta(days=1)
        assert (await request(d, "confirm", token))["status"] == "sent"
        assert (await request(d))["status"] == "sent"
        async with async_session_maker() as db:
            sub = await db.get(DigestSubscription, d.sid)
            assert sub.native_due_at == next_due
            receipt = await db.get(Receipt, sub.native_last_job_id)
            assert (receipt.state, receipt.due_at, receipt.next_due_at) == ("sent", d.due, next_due)
        now = d.due + timedelta(days=4)
        assert await cleanup_terminal_job_history(now=now) == 1
        async with async_session_maker() as db, db.begin():
            assert await db.get(Job, receipt.job_id) is None
            assert not await db.scalar(select(DigestRun.id).filter_by(tenant_id=d.tenant))
            batch = await db.scalar(select(DigestSubscriptionBatch).filter_by(subscription_id=d.sid))
            assert (
                batch.status == "sent"
                and batch.run_id is None
                and batch.generation is None
                and batch.analysis_ids == [d.analysis]
            )
            assert (await db.get(Receipt, receipt.job_id)).expires_at == now + timedelta(days=30)
            row = AIAnalytics(
                tenant_id=d.tenant,
                source_id=vk_sources[0],
                summary_data={"summary": "Next window"},
                analysis_fingerprint="f7-2",
                created_at=d.due + timedelta(hours=1),
            )
            db.add(row)
            await db.flush()
            run = await db.get(TaskRun, d.run)
            run.result = {
                "artifacts": {
                    "analyze": [
                        {"kind": "analysis", "id": i, "source_ids": [vk_sources[0]]} for i in [d.analysis, row.id]
                    ]
                }
            }
        assert (await module.tick(d.due))["enqueued"] == 0
        assert (await module.tick(next_due))["enqueued"] == 1
        assert (await dispatch(d))["status"] == "done"
        assert d.send.await_count == 2
        assert "Next window" in d.send.await_args.args[1] and "Synthetic preview" not in d.send.await_args.args[1]
        await cleanup_terminal_job_history(now=now + timedelta(days=30))
        async with async_session_maker() as db:
            assert not await db.get(Receipt, receipt.job_id)


def inverse(connection):
    migration = importlib.import_module("migrations.current.0002_p22t98f7_digest")
    with Operations.context(MigrationContext.configure(connection)):
        migration.downgrade()


async def test_delete_retains_only_bounded_proof_and_blocks_populated_inverse(workspace, prepared):
    d = prepared
    with workspace.scope():
        await admit(d)
        assert (await dispatch(d))["status"] == "done"
        preview = await task_deletion_service.preview(d.task, scope="series")
        start = datetime.now(timezone.utc)
        await task_deletion_service.confirm(d.task, scope="series", confirmation=preview.confirmation)
        async with async_session_maker() as db, db.begin():
            assert await db.get(Task, d.task) is None and await db.get(DigestSubscription, d.sid) is None
            assert not await db.scalar(select(DigestRun.id).filter_by(tenant_id=d.tenant))
            assert not await db.scalar(select(DigestSubscriptionBatch.id).filter_by(subscription_id=d.sid))
            proof = await db.scalar(select(Receipt).filter_by(subscription_id=d.sid))
            assert not await db.scalar(select(Job.id).filter_by(tenant_id=d.tenant, job_type=module.JOB_TYPE))
            assert proof.state == "sent" and start + timedelta(days=30) <= proof.expires_at <= datetime.now(
                timezone.utc
            ) + timedelta(days=30)
            assert set(Receipt.__table__.columns.keys()) == {
                "job_id",
                "tenant_id",
                "task_id",
                "subscription_id",
                "state",
                "due_at",
                "next_due_at",
                "expires_at",
            }
            with pytest.raises(RuntimeError, match="populated_digest_delivery_inverse_refused"):
                await (await db.connection()).run_sync(inverse)
        assert (await module.tick(d.due + timedelta(days=1)))["enqueued"] == 0
        await cleanup_terminal_job_history(now=proof.expires_at - timedelta(seconds=1))
        async with async_session_maker() as db:
            assert (await db.get(Receipt, proof.job_id)).expires_at == proof.expires_at
        await cleanup_terminal_job_history(now=proof.expires_at)
        async with async_session_maker() as db:
            assert await db.get(Receipt, proof.job_id) is None
        d.send.assert_awaited_once()


async def test_unknown_and_missing_proof_never_replay(workspace, prepared):
    d = prepared
    d.send.side_effect = TimeoutError()
    with workspace.scope():
        await admit(d)
        assert (await dispatch(d))["status"] == "failed"
        assert (await request(d))["status"] == "hold"
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(Receipt).filter_by(subscription_id=d.sid))
            with pytest.raises(RuntimeError, match="populated_digest_delivery_inverse_refused"):
                await (await db.connection()).run_sync(inverse)
        assert (await module.tick(d.due))["enqueued"] == 0
        assert (await request(d))["status"] == "hold"
        d.send.assert_awaited_once()


@pytest.mark.parametrize("field", ["payer", "channel", "owner"])
@pytest.mark.parametrize("before", ["admission", "worker"])
async def test_revocation(workspace, prepared, field, before):
    d = prepared
    with workspace.scope():
        token = (await request(d))["confirmation"]
        if before == "worker":
            await request(d, "confirm", token)
        async with async_session_maker() as db, db.begin():
            if field == "payer":
                (await db.get(PersonalBillingAccount, d.account)).is_active = False
            elif field == "channel":
                (await db.get(TenantChannel, d.channel)).is_digest_target = False
            else:
                (await db.get(Tenant, d.tenant)).plan_holder_user_id = workspace.other_user.id
        with pytest.raises(PermissionError):
            await request(d, "confirm", token)
        if before == "worker":
            assert (await dispatch(d))["status"] == "failed"
        assert (await module.tick(d.due))["enqueued"] == 0
        d.send.assert_not_awaited()


async def test_digest_lock_requires_the_selected_workspace(workspace, prepared):
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            assert not await lock_digest_schedule(db, prepared.tenant, prepared.task)
            assert (await module.send_now(db, prepared.sid))["status"] == "preview"
    for scope in (workspace.scope(1), tenant_scope(prepared.tenant, bypass=True)):
        with scope:
            async with async_session_maker() as db, db.begin():
                assert not await lock_digest_schedule(db, prepared.tenant, prepared.task)
                with pytest.raises(PermissionError):
                    await module.send_now(db, prepared.sid)


@pytest.mark.parametrize("lock", [False, True])
async def test_digest_claim_rechecks_cached_job_before_schedule(workspace, lock):
    now = datetime.now(timezone.utc)
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            job = Job(
                tenant_id=workspace.tenants[0].id,
                job_type="digest",
                status="running",
                run_at=now,
                started_at=now,
                attempts=1,
            )
            db.add(job)
            await db.flush()
        async with async_session_maker() as reader:
            cached = await reader.get(Job, job.id)
            assert await _owned_job(reader, cached) is cached
            async with async_session_maker() as writer, writer.begin():
                await writer.execute(update(Job).where(Job.id == job.id).values(attempts=2))
            with pytest.raises(DeliveryFailure, match="job_claim_lost"):
                await _owned_job(reader, cached, lock=lock)
            assert cached.attempts == 1


async def test_digest_claim_and_snapshot_check_different_schedule_conditions(workspace, prepared):
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            today = datetime.now(timezone.utc).date()
            kwargs = dict(content="Synthetic", period="day", period_start=today, period_end=today)
            assert not await lock_digest_schedule(db, prepared.tenant, prepared.task)
            with pytest.raises(TenantContextError, match="Snapshot schedule unavailable in this workspace"):
                await create_snapshot_in_session(db, agent_task_id=prepared.task, **kwargs)
            snapshot = await create_snapshot_in_session(db, **kwargs)
            assert (await db.get(DigestRun, snapshot.run_id)).agent_task_id is None
            with pytest.raises(PermissionError, match="scheduled_delivery_paused"):
                await JobManager().enqueue("digest.subscription", session=db)
            with pytest.raises(PermissionError, match="retired_schedule_reference"):
                await JobManager().enqueue("digest", agent_task_id=prepared.task, session=db)


async def test_missing_settled_batch_blocks_later_replay(workspace, prepared):
    d = prepared
    with workspace.scope():
        await admit(d)
        assert (await dispatch(d))["status"] == "done"
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(DigestSubscriptionBatch).filter_by(subscription_id=d.sid))
            await db.execute(delete(Receipt).filter_by(subscription_id=d.sid))
        stats = await module.tick(d.due + timedelta(days=1))
        assert stats == {"due": 1, "failed": 1, "enqueued": 0}
        d.send.assert_awaited_once()


async def test_multipart_payer_revocation_stops_next_effect(workspace, prepared):
    d = prepared

    async def revoke(*args, **kwargs):
        async with async_session_maker() as db, db.begin():
            (await db.get(PersonalBillingAccount, d.account)).is_active = False
        return {"outcome": "sent", "message_id": "synthetic"}

    d.send.side_effect = revoke
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            (await db.get(AIAnalytics, d.analysis)).summary_data = {"summary": "Synthetic preview " * 450}
        await admit(d)
        assert (await dispatch(d))["status"] == "failed"
        assert (await module.tick(d.due))["enqueued"] == 0
        async with async_session_maker() as db:
            receipt = await db.scalar(select(Receipt).filter_by(subscription_id=d.sid))
            assert receipt.state == "hold"
            run = await db.scalar(select(DigestRun).filter_by(tenant_id=d.tenant))
            parts = run.delivery_state["targets"][0]["parts"]
            assert len(parts) > 1 and parts[0]["status"] == "sent" and parts[1]["status"] == "pending"
        d.send.assert_awaited_once()


async def test_preview_is_bound_to_saved_content_and_actor(workspace, prepared):
    from app.core.access_catalog import workspace_grants
    from app.core.permissions import permission_scope

    d = prepared
    with workspace.scope():
        view = await request(d)
        with permission_scope(workspace.other_user, member_grants=workspace_grants("owner")):
            with pytest.raises(PermissionError):
                await request(d, "confirm", view["confirmation"])
        async with async_session_maker() as db, db.begin():
            (await db.get(AIAnalytics, d.analysis)).summary_data = {"summary": "changed"}
        with pytest.raises(PermissionError):
            await request(d, "confirm", view["confirmation"])
        async with async_session_maker() as db:
            assert not await db.scalar(select(Receipt.job_id).filter_by(subscription_id=d.sid))
        d.send.assert_not_awaited()


async def test_full_offboarding_cascades_proof_before_expiry(workspace, prepared):
    d = prepared
    with workspace.scope():
        await admit(d)
        preview = await task_deletion_service.preview(d.task, scope="series")
        await task_deletion_service.confirm(d.task, scope="series", confirmation=preview.confirmation)
        async with async_session_maker() as db:
            proof = await db.scalar(select(Receipt).filter_by(subscription_id=d.sid))
            assert proof.state == "cancelled" and proof.expires_at > datetime.now(timezone.utc)
            # Rehearse the full offboarding FK path inside a rollback-only transaction.
            await db.execute(delete(Tenant).filter_by(id=d.tenant))
            assert not await db.scalar(select(Receipt.job_id).filter_by(subscription_id=d.sid))
            await db.rollback()
        d.send.assert_not_awaited()


async def browser_preview(client, sid):
    import os
    from urllib.parse import urlsplit

    from playwright.async_api import async_playwright

    async def serve(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "testserver":
            await route.abort()
            return
        if req.method == "GET" and (url.path == "/web/digests" or url.path.startswith("/static/")):
            response = await client.get(req.url)
        elif req.method == "POST" and url.path == "/web/digests/send-now":
            response = await client.post(
                req.url, content=req.post_data_buffer, headers={"content-type": req.headers["content-type"]}
            )
        else:
            await route.abort()
            return
        await route.fulfill(
            status=response.status_code,
            headers={"content-type": response.headers.get("content-type", "")},
            body=response.content,
        )

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        try:
            page = await browser.new_page()
            page.set_default_timeout(7000)
            await page.route("**/*", serve)
            await page.goto("http://testserver/web/digests")
            card = page.locator(f"#subscription-{sid}")
            async with page.expect_navigation():
                await card.get_by_role("button", name="Отправить сейчас").press("Enter")
            assert "Synthetic preview" in await card.inner_text()
            for width in (390, 1280):
                await page.set_viewport_size({"width": width, "height": 850})
                for mode in ("light", "dark"):
                    await page.evaluate("mode => window.AppTheme.setMode(mode)", mode)
                    assert await page.evaluate("document.documentElement.classList.contains('dark')") == (
                        mode == "dark"
                    )
                    assert await card.evaluate(
                        "el=>el.scrollWidth<=el.clientWidth+1 && el.getBoundingClientRect().right<=innerWidth"
                    )
                    assert await card.get_by_role("button", name="Подтвердить отправку").is_visible()
            async with page.expect_navigation():
                await card.get_by_role("link", name="Отмена").click()
            assert not await card.get_by_role("button", name="Подтвердить отправку").count()
        finally:
            await browser.close()


async def test_active_worker_fences_second_claim_and_late_replay(workspace, prepared):
    d = prepared
    entered, release = asyncio.Event(), asyncio.Event()

    async def sending(*args, **kwargs):
        entered.set()
        await asyncio.wait_for(release.wait(), timeout=15)
        return {"outcome": "sent", "message_id": "synthetic"}

    d.send.side_effect = sending
    with workspace.scope():
        view = await request(d)
        pending = await request(d, "confirm", view["confirmation"])
        assert pending["enqueued"]
        async with async_session_maker() as db:
            job_id = (await db.get(DigestSubscription, d.sid)).native_last_job_id
        worker = asyncio.create_task(dispatch(d))
        try:
            await asyncio.wait_for(entered.wait(), timeout=15)
            assert await JobManager.claim_job(job_id, now=d.due + timedelta(days=1)) is None
            assert (await module.tick(d.due))["enqueued"] == 0
            assert (await request(d, "confirm", view["confirmation"]))["status"] == "hold"
        finally:
            release.set()
            outcome = await worker
        assert outcome["status"] == "done"
        d.send.assert_awaited_once()
        # Rehearse stale operator replay after both Kirov and UTC midnight.
        # Even a newly acquired attempt must not inherit delivery authority.
        late = d.due + timedelta(hours=19)
        async with async_session_maker() as db, db.begin():
            job = await db.get(Job, job_id)
            job.max_attempts = 2
            job.status, job.run_at = "pending", late
        retry = await JobManager.claim_job(job_id, now=late)
        assert retry and retry.attempts == 2
        assert (await _execute_claimed(retry))["status"] == "failed"
        assert (await module.tick(d.due))["enqueued"] == 0
        async with async_session_maker() as db:
            assert (await db.get(DigestSubscription, d.sid)).native_due_at == d.due + timedelta(days=1)
            assert (await db.get(Receipt, job_id)).state == "sent"
        d.send.assert_awaited_once()


@pytest.mark.parametrize("change", ["disabled", "pruned", "job", "receipt", "attempt", "snapshot"])
async def test_lost_pending_proof_requires_review(workspace, prepared, monkeypatch, change):
    from app.web.digests import _center_data, _identity

    d = prepared
    with workspace.scope():
        pending = await admit(d)
        async with async_session_maker() as db, db.begin():
            sub = await db.get(DigestSubscription, d.sid)
            job_id = sub.native_last_job_id
            if change == "job":
                await db.delete(await db.get(Job, job_id))
            if change == "receipt":
                await db.delete(await db.get(Receipt, job_id))
            if change == "attempt":
                (await db.get(Job, job_id)).attempts = 1
            if change == "snapshot":
                (await db.scalar(select(DigestRun).filter_by(tenant_id=d.tenant))).content = "changed"
        if change in ("disabled", "pruned"):
            with monkeypatch.context() as m:
                m.setattr(settings, "DIGEST_CANONICAL_DELIVERY_ENABLED", False)
                assert (await dispatch(d))["status"] == "failed"
            if change == "pruned":
                assert await cleanup_terminal_job_history(now=d.due + timedelta(days=4)) == 1
        async with async_session_maker() as db:
            rendered = await _center_data(db, await _identity(db))
            assert rendered["subscriptions"][0]["last_outcome"] == "verify"
        assert (await module.tick(d.due))["enqueued"] == 0
        async with async_session_maker() as db:
            sub = await db.get(DigestSubscription, d.sid)
            assert sub.protected_handoff["phase"] == "hold" and sub.native_due_at == d.due
            if change != "receipt":
                assert (await db.get(Receipt, job_id)).state == "hold"
            if change == "pruned":
                assert not await db.scalar(select(DigestRun.id).filter_by(tenant_id=d.tenant))
        assert (await request(d)) == {"status": "hold", "due": d.due}
        assert (await request(d, "cancel", pending["cancel"]))["status"] == "hold"
        d.send.assert_not_awaited()


@pytest.mark.parametrize("change", ["attempt", "snapshot"])
@pytest.mark.parametrize("before_delete", ["direct", "tick", "prune"])
async def test_ambiguous_delivery_is_never_recorded_as_cancelled(workspace, prepared, change, before_delete):
    d = prepared
    with workspace.scope():
        await admit(d)
        async with async_session_maker() as db, db.begin():
            job_id = (await db.get(DigestSubscription, d.sid)).native_last_job_id
            job = await db.get(Job, job_id)
            if change == "attempt":
                job.attempts = 1
            else:
                (await db.scalar(select(DigestRun).filter_by(tenant_id=d.tenant))).content = "changed"
            if before_delete == "prune":
                job.status = "failed"
                job.finished_at = datetime.now(timezone.utc) - timedelta(days=3)
        if before_delete == "tick":
            assert (await module.tick(d.due))["enqueued"] == 0
        if before_delete == "prune":
            assert await cleanup_terminal_job_history() == 1
        preview = await task_deletion_service.preview(d.task, scope="series")
        await task_deletion_service.confirm(d.task, scope="series", confirmation=preview.confirmation)
        async with async_session_maker() as db:
            proof = await db.get(Receipt, job_id)
            assert proof.state == "hold" and proof.expires_at is not None
            assert not await db.get(Job, job_id)
            assert not await db.get(DigestSubscription, d.sid)
            assert not await db.scalar(select(DigestRun.id).filter_by(tenant_id=d.tenant))
        d.send.assert_not_awaited()
