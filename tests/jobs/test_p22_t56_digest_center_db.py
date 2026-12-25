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
    AIAnalytics,
    DigestSubscription,
    DigestSubscriptionBatch,
    Job,
    Tenant,
    TenantUser,
    User,
)
from app.models.managers.base_manager import BaseManager
from app.models.planner import TaskRun
from app.services.digest import subscriptions
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.types import ActionType
from scripts.migrations.schedule_commands import ScheduleCommands
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
from tests.shared.legacy_admission import LegacyAdmission
from tests.shared.legacy_schedules import AgentTask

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


async def _existing_alias(session, workspace, task_id, *, foreign=False):
    tenant = workspace.tenants[0].id
    alias = AgentTask(
        tenant_id=workspace.tenants[1].id if foreign else tenant,
        name=f"task-digest:{task_id}",
        job_type=subscriptions.JOB_TYPE,
        cron_expr=subscriptions.PRESETS["day"],
        payload={},
        is_active=True,
    )
    session.add(alias)
    await session.flush()
    return alias


async def _existing_subscription(session, workspace, task_id, *, foreign=False):
    """Seed an existing row directly. No public creation or queue admission."""
    tenant = workspace.tenants[0].id
    alias = await _existing_alias(session, workspace, task_id, foreign=foreign)
    sub = DigestSubscription(
        tenant_id=tenant,
        task_id=task_id,
        creator_id=workspace.user.id,
        period="day",
        is_active=True,
        schedule_id=alias.id,
    )
    session.add(sub)
    await session.flush()
    return sub


async def prepare(workspace, sources, *, subscribe=True, title="Digest center task"):
    with workspace.scope():
        task = await task_service.create(CreateTask(title=title))
        revision = await execution_plan_service.publish(task.id, task.version, _vk_collect(sources[0]))
        receipt = await task_run_service.admit_manual(
            task.id, expected_revision=revision.revision, request_key=f"initial:{task.id}"
        )
        async with async_session_maker() as session, session.begin():
            sub = await _existing_subscription(session, workspace, task.id) if subscribe else None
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


@pytest.mark.parametrize("operation", ["create", "resume", "brief"])
async def test_lifting_delivery_hold_cannot_restore_retired_writers(workspace, monkeypatch, operation):
    from app.services.social.brief_schedule import configure_schedule

    monkeypatch.setattr("app.tasks.schedule_storage.PAUSED_DELIVERY_JOBS", frozenset())
    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Retired delivery"))
        async with async_session_maker() as session, session.begin():
            if operation == "resume":
                sub = await _existing_subscription(session, workspace, task.id)
                stopped = await subscriptions.configure(session, task.id, "no", timezone_name="UTC")
                assert stopped.id == sub.id and not stopped.is_active
            with pytest.raises(PermissionError, match="scheduled_delivery_paused"):
                if operation == "brief":
                    await configure_schedule(tenant, workspace.user.id, local_time="08:00", timezone_name="UTC")
                else:
                    await subscriptions.configure(session, task.id, "week", timezone_name="UTC")

    async with async_session_maker() as session:
        aliases = list(await session.scalars(select(AgentTask).filter_by(tenant_id=tenant)))
        subscriptions_seen = list(await session.scalars(select(DigestSubscription).filter_by(tenant_id=tenant)))
        if operation == "resume":
            (alias,) = aliases
            (saved,) = subscriptions_seen
            assert saved.id == sub.id and saved.schedule_id == alias.id
            assert saved.period == "day" and not saved.is_active
            assert not alias.is_active and alias.next_run_at is None
        else:
            assert not aliases and not subscriptions_seen
        assert await session.scalar(select(Job.id).filter_by(tenant_id=tenant)) is None


async def test_add_edit_resume_and_morning_schedule_are_paused(workspace, vk_sources, client):
    prepared = await prepare(workspace, vk_sources, subscribe=False)
    empty = await client.get("/web/digests")
    assert "Рассылок пока нет" in empty.text and "временно приостановлены" in empty.text
    csrf = await token(client)
    for path, data in [
        ("/web/digests/subscriptions", {"task_id": prepared.task.id, "period": "day"}),
        ("/web/digests/morning/schedule", {"local_time": "07:00", "tz": "UTC", "channel": "inbox"}),
    ]:
        assert (await client.post(path, data={**data, "_csrf": csrf})).status_code == 409
    async with async_session_maker() as session:
        assert not list(await session.scalars(select(AgentTask).filter_by(tenant_id=workspace.tenants[0].id)))
        assert not list(await session.scalars(select(DigestSubscription).filter_by(tenant_id=workspace.tenants[0].id)))
    old = await prepare(workspace, vk_sources, title="Saved subscription")
    prefix = f"/web/digests/subscriptions/{old.sid}"
    assert (await client.post(f"{prefix}/edit", data={"period": "week", "_csrf": csrf})).status_code == 409
    assert (await client.post(f"{prefix}/toggle", data={"enabled": "0", "_csrf": csrf})).status_code == 200
    assert (await client.post(f"{prefix}/toggle", data={"enabled": "1", "_csrf": csrf})).status_code == 409
    async with async_session_maker() as session:
        sub = await session.get(DigestSubscription, old.sid)
        assert not sub.is_active and sub.period == "day"
        assert not (await session.get(AgentTask, sub.schedule_id)).is_active
        assert not list(await session.scalars(select(Job).filter_by(tenant_id=workspace.tenants[0].id)))


@pytest.mark.parametrize("kind", ["digest.subscription", "social.brief", "social.brief.native"])
async def test_stale_schedule_cannot_rearm_or_advance(workspace, kind):
    from app.tasks.schedule_storage import ScheduleRetired

    now = datetime.now(timezone.utc)
    due = now - timedelta(hours=1)
    tenant = workspace.tenants[0].id
    with workspace.scope():
        commands = ScheduleCommands()
        with pytest.raises(ScheduleRetired, match="scheduled_delivery_paused"):
            await commands.reject_create(name="New delivery", job_type=kind, cron_expr="0 7 * * *")
        async with async_session_maker() as db, db.begin():
            old = AgentTask(
                tenant_id=tenant,
                name="Existing delivery",
                job_type=kind,
                cron_expr="0 7 * * *",
                is_active=True,
                next_run_at=due,
                payload={},
            )
            db.add(old)
            await db.flush()
            schedule_id = old.id
        assert not hasattr(commands, "get_due")
        assert not hasattr(commands, "_admit_task_run")
        assert (
            await LegacyAdmission()._admit_task_run(schedule_id, now=now, scheduled=True, expected_next_run_at=due)
            is None
        )
        assert await LegacyAdmission()._admit_task_run(schedule_id, now=now) is None
        async with async_session_maker() as db:
            assert (await db.get(AgentTask, schedule_id)).next_run_at == due
            assert await db.scalar(select(Job.id).filter_by(tenant_id=tenant)) is None
        assert not (await commands.stop(schedule_id, is_active=False)).is_active
        with pytest.raises(ScheduleRetired, match="scheduled_delivery_paused"):
            await commands.stop(schedule_id, is_active=True)


async def test_preview_is_scoped_and_repeated_send_is_blocked(workspace, vk_sources, client):
    own = await prepare(workspace, vk_sources, title="Included analysis")
    other = await prepare(workspace, vk_sources, title="Excluded analysis")
    assert own.sid != other.sid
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
        assert response.status_code == 409
    async with async_session_maker() as session:
        own_sub = await session.get(DigestSubscription, own.sid)
        assert not list(await session.scalars(select(Job).filter_by(tenant_id=workspace.tenants[0].id)))
        assert own_sub.last_sent_at is None
        assert not list(await session.scalars(select(DigestSubscriptionBatch)))


async def test_native_dormant_subscription_status_does_not_admit_work(workspace, vk_sources, client, monkeypatch):
    from bs4 import BeautifulSoup

    from app.core.config import settings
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
    assert card and "Отправка приостановлена" in card.get_text()
    assert "не запланирована" in card.select_one("[data-digest-next]").get_text()
    assert not card.select_one('form[action$="/send-now"]')
    async with async_session_maker() as session:
        sub = await session.get(DigestSubscription, prepared.sid)
        assert sub.native_last_job_id is None
        assert not list(await session.scalars(select(Job).filter_by(tenant_id=workspace.tenants[0].id)))

    monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", True)
    with workspace.scope():
        assert await admit_due_subscription(prepared.sid, due, now=due + timedelta(minutes=3)) is None
    response = await client.post(
        "/web/digests/send-now", data={"subscription_id": prepared.sid, "_csrf": await token(client)}
    )
    assert response.status_code == 409
    async with async_session_maker() as session:
        sub = await session.get(DigestSubscription, prepared.sid)
        assert sub.native_last_job_id is None and sub.native_due_at == due
        assert not list(await session.scalars(select(Job).filter_by(tenant_id=workspace.tenants[0].id)))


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
    assert response.status_code == 409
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
    assert page.status_code == 200 and prepared.task.title in page.text and "временно приостановлены" in page.text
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
    assert line is None
    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            subscription = await _existing_subscription(session, workspace, prepared.task.id)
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


@pytest.mark.parametrize("operation", ["create", "foreign", "bulk"])
async def test_manager_cannot_create_subscription(workspace, operation):
    assert DigestSubscription.objects is None
    manager = BaseManager(DigestSubscription)
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Unsubscribed"))
        async with async_session_maker() as db:
            alias = await _existing_alias(db, workspace, task.id, foreign=operation == "foreign")
            values = dict(task_id=task.id, schedule_id=alias.id, period="day")
            transaction = db.get_transaction()
            with pytest.raises(PermissionError, match="Direct writes are disabled for DigestSubscription"):
                if operation == "bulk":
                    await manager.bulk_create([values], session=db)
                else:
                    await manager.create(session=db, **values)
            assert transaction is not None and db.get_transaction() is transaction
            assert not await manager.exists(session=db)
            await db.rollback()


@pytest.mark.parametrize("operation", ["relink", "retarget", "resume", "delete_id", "delete_filter", "delete_manager"])
async def test_manager_cannot_rewrite_or_drop_subscription(workspace, operation):
    manager = BaseManager(DigestSubscription)
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Existing subscription"))
        other = await task_service.create(CreateTask(title="Different task"))
        async with async_session_maker() as db:
            sub = await _existing_subscription(db, workspace, task.id)
            sub.protected_handoff = {"mode": "confirmed"}
            sid, original = sub.id, sub.schedule_id
            alternate = await _existing_alias(db, workspace, other.id, foreign=True)
            day = datetime.now(timezone.utc).date()
            batch = DigestSubscriptionBatch(
                tenant_id=sub.tenant_id, subscription_id=sid, period_start=day, period_end=day, status="sent"
            )
            db.add(batch)
            await db.flush()
            point = await db.begin_nested()
            await subscriptions.configure(db, task.id, "no", timezone_name="UTC")
            await db.flush()
            rows = manager.filter(id=sid, session=db)
            with pytest.raises(PermissionError, match="Direct writes are disabled for DigestSubscription"):
                if operation == "relink":
                    await manager.update_by_id(sid, session=db, schedule_id=alternate.id)
                elif operation == "retarget":
                    await rows.update(task_id=other.id)
                elif operation == "resume":
                    await rows.update(is_active=True)
                elif operation == "delete_id":
                    await manager.delete_by_id(sid, session=db)
                elif operation == "delete_filter":
                    await rows.delete()
                else:
                    await manager.delete(id=sid, session=db)
            assert db.get_nested_transaction() is point
            await db.refresh(sub)
            await db.refresh(batch)
            assert (sub.task_id, sub.schedule_id, sub.is_active) == (task.id, original, False)
            assert sub.protected_handoff == {"mode": "cancelled"}
            assert (batch.subscription_id, batch.status) == (sid, "sent")
            await point.rollback()
            restored = await manager.get(id=sid, session=db)
            assert restored.is_active and restored.protected_handoff == {"mode": "confirmed"}
            await db.rollback()
        assert not await manager.exists()


@pytest.mark.parametrize("kind", ["wrong_name", "wrong_job", "foreign", "owner", "valid"])
async def test_stop_and_delete_only_owned_digest_alias(workspace, vk_sources, kind):
    from app.models import Source
    from app.services.commands.task_deletion import task_deletion_service

    with workspace.scope():
        task = await task_service.create(CreateTask(title="Alias boundary"))
        async with async_session_maker() as db:
            sub = await _existing_subscription(db, workspace, task.id, foreign=kind == "foreign")
            alias = await db.get(AgentTask, sub.schedule_id)
            if kind == "wrong_name":
                alias.name = "unrelated"
            elif kind == "wrong_job":
                alias.job_type = "social.brief"
            elif kind == "owner":
                source = await db.get(Source, vk_sources[0])
                source.lane_private = True
                source.owner_task_id = alias.id
            due = datetime.now(timezone.utc)
            alias.next_run_at = due
            sub.protected_handoff = {"mode": "confirmed"}
            job = Job(
                tenant_id=alias.tenant_id,
                agent_task_id=alias.id,
                job_type=alias.job_type,
                status="pending",
                payload={},
                run_at=due,
            )
            db.add(job)
            await db.flush()
            aid, jid = alias.id, job.id
            point = await db.begin_nested()
            await subscriptions.configure(db, task.id, "no", timezone_name="UTC")
            assert not sub.is_active and sub.protected_handoff["mode"] == "cancelled"
            stopped = kind in {"owner", "valid"}
            assert alias.is_active == (not stopped)
            assert alias.next_run_at == (None if stopped else due)
            await point.rollback()
            preview = await task_deletion_service.preview(task.id, scope="occurrence", session=db)
            await task_deletion_service.confirm(
                task.id, scope="occurrence", confirmation=preview.confirmation, session=db
            )
            db.expire_all()
            assert (await db.get(Job, jid) is None) == (kind == "valid")
            kept = await db.get(AgentTask, aid)
            assert (kept is None) == (kind == "valid")
            if kind == "owner":
                assert (await db.get(Source, vk_sources[0])).owner_task_id == aid
                assert not kept.is_active and kept.next_run_at is None
            elif kept:
                assert kept.is_active and kept.next_run_at == due


async def test_canonical_delete_without_schedule_storage_and_after_handback(workspace):
    import ast
    import inspect

    from app.core.config import settings
    from app.models.planner import Task
    from app.services.commands import task_deletion
    from app.tasks.maintenance import check_guards
    from tests.shared.maintenance_storage import contract_schedules

    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("physical contraction requires the private drill cluster")
    service = task_deletion.task_deletion_service
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Native task"))
        async with async_session_maker() as db:
            for contract in (True, False):
                point = await db.begin_nested()
                if contract:
                    await contract_schedules(db)
                assert await check_guards(db) is not contract
                preview = await service.preview(task.id, scope="occurrence", session=db)
                await service.confirm(task.id, scope="occurrence", confirmation=preview.confirmation, session=db)
                assert await db.get(Task, task.id, populate_existing=True) is None
                await point.rollback()
                assert await check_guards(db)
                assert await db.get(Task, task.id, populate_existing=True) is not None

    # An eagerly imported model would still be available after dropping the SQL tables.
    tree = ast.parse(inspect.getsource(task_deletion))
    imports = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert imports.isdisjoint({"app.models.scheduling.agent_task", "app.services.planner.legacy_migration"})
    assert not any(isinstance(node, ast.alias) and node.name == "AgentTask" for node in ast.walk(tree))
    fields = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert fields.isdisjoint({"agent_task_id", "owner_task_id"})


@pytest.mark.parametrize("locked", ["subscription", "schedule", "job"])
async def test_digest_cleanup_refuses_busy_rows_and_retries_in_caller_transaction(workspace, locked):
    from sqlalchemy import text

    from app.models.planner import Task
    from app.services.commands.task_deletion import task_deletion_service
    from app.services.planner.tasks import PlannerConflict

    with workspace.scope():
        task = await task_service.create(CreateTask(title="Busy digest"))
        async with async_session_maker() as db, db.begin():
            sub = await _existing_subscription(db, workspace, task.id)
            job = Job(
                tenant_id=sub.tenant_id,
                agent_task_id=sub.schedule_id,
                job_type=subscriptions.JOB_TYPE,
                status="pending",
                payload={},
                run_at=datetime.now(timezone.utc),
            )
            db.add(job)
            await db.flush()
            sid, aid, jid = sub.id, sub.schedule_id, job.id

        async with async_session_maker() as caller, async_session_maker() as worker:
            preview = await task_deletion_service.preview(task.id, scope="occurrence", session=caller)
            transaction = caller.get_transaction()

            async def confirm():
                await task_deletion_service.confirm(
                    task.id, scope="occurrence", confirmation=preview.confirmation, session=caller
                )

            async def intact():
                assert await caller.get(Task, task.id, populate_existing=True) is not None
                assert (await caller.get(DigestSubscription, sid, populate_existing=True)).is_active
                assert (await caller.get(AgentTask, aid, populate_existing=True)).is_active
                assert (await caller.get(Job, jid, populate_existing=True)).agent_task_id == aid

            model, key = {"subscription": (DigestSubscription, sid), "schedule": (AgentTask, aid), "job": (Job, jid)}[
                locked
            ]
            assert await worker.get(model, key, with_for_update=True) is not None
            # Only NOWAIT should map to worker_busy. A blocking delete must fail this test.
            await caller.execute(text("SET LOCAL lock_timeout = 0"))
            await caller.execute(text("SET LOCAL statement_timeout = '3s'"))
            with pytest.raises(PlannerConflict, match="task_delete_worker_busy"):
                await confirm()
            assert transaction is not None and caller.get_transaction() is transaction
            await intact()
            await worker.rollback()
            point = await caller.begin_nested()
            await confirm()
            for model, key in ((Task, task.id), (DigestSubscription, sid), (AgentTask, aid), (Job, jid)):
                assert await caller.get(model, key, populate_existing=True) is None
            await point.rollback()
            await intact()
