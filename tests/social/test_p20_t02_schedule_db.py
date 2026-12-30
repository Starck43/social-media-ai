"""PostgreSQL acceptance for signed social brief schedules and D18 dedup."""

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import String, cast, delete, event, select, text

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_engine, async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import (
    ActionAuditEvent,
    AIAnalytics,
    Job,
    Notification,
    NotificationDelivery,
    NotificationReceipt,
    Platform,
    Source,
    TenantUser,
)
from app.services.notifications.messenger import messenger_service
from app.services.notifications.reminders import reminder_notifications
from app.services.social.brief_schedule import (
    schedule_for_task,
    verify_occurrence_token,
)
from app.services.social.morning_brief import SocialBriefRepository, preview
from app.types import PeriodType, PlatformType, SourceType
from scripts.migrations.schedule_commands import ScheduleCommands
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401
from tests.shared.legacy_admission import LegacyAdmission
from tests.shared.legacy_brief import historical_brief_notifications
from tests.shared.legacy_brief_dispatch import publish_dispatch
from tests.shared.legacy_delivery import configure_schedule
from tests.shared.legacy_schedules import AgentTask, schedule_rows
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
UTC = timezone.utc


@pytest.fixture(autouse=True)
def isolated_schema():
    require_isolated_schema()


def owner_scope(world, *, user_index=0):
    stack = ExitStack()
    stack.enter_context(tenant_scope(world.tenants[0].id))
    stack.enter_context(permission_scope(world.users[user_index], member_grants=workspace_grants("owner")))
    return stack


@pytest.fixture
async def brief_world(personal_world, monkeypatch):
    # Only the historical fixture exercises the delivery protocol behind the T101 hold.
    monkeypatch.setattr("app.tasks.schedule_storage.PAUSED_DELIVERY_JOBS", frozenset())
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    world = personal_world
    tenant_id = world.tenants[0].id
    try:
        yield world
    finally:
        with tenant_scope(bypass=True):
            async with async_session_maker() as session, session.begin():
                event_ids = select(Notification.id).where(
                    Notification.tenant_id == tenant_id,
                    Notification.related_entity_type == "social_morning_brief",
                )
                await session.execute(
                    delete(NotificationDelivery).where(NotificationDelivery.notification_id.in_(event_ids))
                )
                await session.execute(
                    delete(NotificationReceipt).where(NotificationReceipt.notification_id.in_(event_ids))
                )
                await session.execute(delete(Notification).where(Notification.id.in_(event_ids)))
                task_ids = select(AgentTask.id).where(
                    AgentTask.tenant_id == tenant_id, AgentTask.job_type == "social.brief"
                )
                await session.execute(text("SELECT set_config('app.action_audit_retention', 'on', true)"))
                await session.execute(
                    delete(ActionAuditEvent).where(
                        ActionAuditEvent.tenant_id == tenant_id,
                        ActionAuditEvent.action == "scheduling.task_admit",
                        ActionAuditEvent.resource_id.in_(
                            select(cast(AgentTask.id, String)).where(
                                AgentTask.tenant_id == tenant_id, AgentTask.job_type == "social.brief"
                            )
                        ),
                    )
                )
                await session.execute(delete(Job).where(Job.tenant_id == tenant_id, Job.agent_task_id.in_(task_ids)))
                await session.execute(delete(AgentTask).where(AgentTask.id.in_(task_ids)))
                source_ids = select(Source.id).where(
                    Source.tenant_id.in_([tenant.id for tenant in world.tenants]),
                    Source.external_id.like(f"{world.tag}-brief-%"),
                )
                await session.execute(delete(AIAnalytics).where(AIAnalytics.source_id.in_(source_ids)))
                await session.execute(delete(Source).where(Source.id.in_(source_ids)))
                remaining_notifications = await session.scalar(
                    select(Notification.id)
                    .where(
                        Notification.tenant_id == tenant_id,
                        Notification.related_entity_type == "social_morning_brief",
                    )
                    .limit(1)
                )
                remaining_tasks = await session.scalar(
                    select(AgentTask.id)
                    .where(AgentTask.tenant_id == tenant_id, AgentTask.job_type == "social.brief")
                    .limit(1)
                )
                assert remaining_notifications is None
                assert remaining_tasks is None


async def test_preview_reads_only_authorized_current_tenant_sources(brief_world, monkeypatch):
    world = brief_world
    tenant_a, tenant_b = (tenant.id for tenant in world.tenants)
    platform = await Platform.objects.get(platform_type=PlatformType.VK)
    end_date = datetime.now(UTC).date() - timedelta(days=2)
    observed_now = datetime.combine(end_date, datetime.min.time(), UTC) + timedelta(hours=12)
    with tenant_scope(bypass=True):
        async with async_session_maker() as session, session.begin():
            source_a = Source(
                tenant_id=tenant_a,
                platform_id=platform.id,
                name="Synthetic authorized brief source A",
                source_type=SourceType.PUBLIC,
                external_id=f"{world.tag}-brief-a",
                params={},
                is_active=True,
            )
            source_b = Source(
                tenant_id=tenant_b,
                platform_id=platform.id,
                name="Synthetic foreign brief source B",
                source_type=SourceType.PUBLIC,
                external_id=f"{world.tag}-brief-b",
                params={},
                is_active=True,
            )
            session.add_all([source_a, source_b])
            await session.flush()
            row_a = AIAnalytics(
                tenant_id=tenant_a,
                source_id=source_a.id,
                analysis_date=end_date,
                period_type=PeriodType.DAY,
                analysis_fingerprint=f"{world.tag}-brief-a",
                summary_data={"analysis_title": "URGENT authorized evidence"},
            )
            row_b = AIAnalytics(
                tenant_id=tenant_b,
                source_id=source_b.id,
                analysis_date=end_date,
                period_type=PeriodType.DAY,
                analysis_fingerprint=f"{world.tag}-brief-b",
                summary_data={"analysis_title": "URGENT foreign evidence"},
            )
            session.add_all([row_a, row_b])
            await session.flush()
            own_analysis_id = row_a.id
            foreign_analysis_id = row_b.id

    async def authorized_sources(self, sources):
        return {source.id: SimpleNamespace(blocked=False, service_only=True) for source in sources}

    monkeypatch.setattr(SocialBriefRepository, "access", authorized_sources)
    with owner_scope(world):
        brief = await preview(
            tenant_a,
            world.users[0].id,
            days=1,
            now=observed_now,
            timezone_name="Europe/Kirov",
            report_start=end_date,
            report_end=end_date,
        )
        assert [item.authoritative_ref for item in brief.items] == [f"analysis:{own_analysis_id}"]
        assert f"analysis:{foreign_analysis_id}" not in {item.authoritative_ref for item in brief.items}

        async with async_session_maker() as session, session.begin():
            current = await session.get(Source, source_a.id)
            current.is_active = False
        after_revoke = await preview(
            tenant_a,
            world.users[0].id,
            days=1,
            now=observed_now,
            timezone_name="Europe/Kirov",
            report_start=end_date,
            report_end=end_date,
        )
        assert after_revoke.items == ()
        assert any("недоступен" in notice for notice in after_revoke.notices)


@pytest.mark.parametrize("entry", ["registered_job", "direct_publication"])
async def test_retired_brief_cannot_publish_a_signed_occurrence(brief_world, monkeypatch, entry):
    """A valid past job or direct publisher cannot bypass retirement."""
    from app.jobs.handlers import HANDLERS
    from app.services.social import brief_schedule

    world = brief_world
    tenant = world.tenants[0].id
    monkeypatch.setattr(settings, "SECRET_KEY", "p20-t02-test-secret")
    with owner_scope(world):
        task = await configure_schedule(
            tenant,
            world.users[0].id,
            local_time="07:05",
            timezone_name="Europe/Kirov",
            days=2,
            channel="inbox",
            now=datetime.now(UTC) - timedelta(days=3),
        )
        token = task.payload["signed_config"]
        due = task.next_run_at
        schedule = schedule_for_task(task)
        payload = {
            **task.payload,
            "agent_task_id": task.id,
            "scheduled_for": due.isoformat(),
            "occurrence_token": brief_schedule.occurrence_token(tenant, task.id, token, due),
        }
        statements = []

        def observe(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(async_engine.sync_engine, "before_cursor_execute", observe)
        try:
            if entry == "registered_job":
                assert await HANDLERS["social.brief"](payload) == {
                    "status": "skipped",
                    "reason": "schedule_unavailable",
                }
            else:
                assert (
                    await brief_schedule.publish_dispatch(
                        schedule, task_id=task.id, task_config_token=token, scheduled_for=due
                    )
                    is None
                )
        finally:
            event.remove(async_engine.sync_engine, "before_cursor_execute", observe)
        assert not statements
        async with async_session_maker() as db:
            assert await db.scalar(select(Notification.id).filter_by(tenant_id=tenant)) is None
            assert await db.scalar(select(NotificationDelivery.id).filter_by(tenant_id=tenant)) is None


@pytest.mark.parametrize(
    "initial,terminal,reason",
    [("pending", "blocked", "recipient_or_task_unavailable"), ("sending", "unknown", "outcome_unconfirmed")],
)
async def test_retired_brief_retry_ignores_live_signed_schedule(brief_world, monkeypatch, initial, terminal, reason):
    """A future change to the pause list cannot revive a v1 external delivery."""
    world = brief_world
    tenant_id = world.tenants[0].id
    monkeypatch.setattr(settings, "SECRET_KEY", "p20-t02-test-secret")
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://brief.example.test")
    transport = AsyncMock()
    monkeypatch.setattr(messenger_service, "send_notification", transport)
    with owner_scope(world):
        task = await configure_schedule(
            tenant_id,
            world.users[0].id,
            local_time="07:05",
            timezone_name="Europe/Kirov",
            days=2,
            channel="telegram",
            notify_confirmed=True,
            now=datetime.now(UTC) - timedelta(days=3),
        )
        notice = await publish_dispatch(
            schedule_for_task(task),
            task_id=task.id,
            task_config_token=task.payload["signed_config"],
            scheduled_for=task.next_run_at,
        )
        assert notice is not None
    reads = []

    def observe(conn, cursor, statement, parameters, context, executemany):
        if "agent_tasks" in statement.lower() or "agent_task_sources" in statement.lower():
            reads.append(statement)

    now = datetime.now(UTC) + timedelta(minutes=1)
    with tenant_scope(tenant_id):
        async with async_session_maker() as db, db.begin():
            delivery = await db.scalar(
                select(NotificationDelivery).where(NotificationDelivery.notification_id == notice)
            )
            assert delivery.state == "pending"
            if initial == "sending":
                delivery.state = initial
                delivery.started_at = now - timedelta(minutes=5)
            delivery_id = delivery.id
        event.listen(async_engine.sync_engine, "before_cursor_execute", observe)
        try:
            async with async_session_maker() as db:
                row = await db.get(NotificationDelivery, delivery_id)
                assert await reminder_notifications._rights(db, row) is None
            result = await reminder_notifications.dispatch_pending(now=now)
            assert result[terminal] == 1 and sum(result.values()) == 1
            assert not any((await reminder_notifications.dispatch_pending(now=now + timedelta(minutes=5))).values())
        finally:
            event.remove(async_engine.sync_engine, "before_cursor_execute", observe)
        assert not reads
        transport.assert_not_awaited()
        async with async_session_maker() as db:
            row = await db.get(NotificationDelivery, delivery_id)
            assert (row.state, row.error_code) == (terminal, reason)
            assert (await db.get(Notification, notice)).related_entity_type == "social_morning_brief"
            assert await db.scalar(select(NotificationReceipt.id).where(NotificationReceipt.notification_id == notice))


async def test_schedule_admission_notification_dedup_and_revoked_dispatch(brief_world, monkeypatch):
    world = brief_world
    tenant_id = world.tenants[0].id
    user_id = world.users[0].id
    monkeypatch.setattr(settings, "SECRET_KEY", "p20-t02-test-secret")
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://brief.example.test")
    transport = AsyncMock(return_value={"telegram": {"success": True}})
    monkeypatch.setattr(messenger_service, "send_notification", transport)

    async def authorized_sources(self, sources):
        return {source.id: SimpleNamespace(blocked=False, service_only=True) for source in sources}

    monkeypatch.setattr(SocialBriefRepository, "access", authorized_sources)
    before = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(days=5)

    with owner_scope(world):
        task = await configure_schedule(
            tenant_id,
            user_id,
            local_time="07:05",
            timezone_name="Europe/Kirov",
            days=2,
            channel="telegram",
            notify_confirmed=True,
            now=before,
        )
        assert task.job_type == "social.brief" and task.is_active
        assert task.next_run_at is not None

        with pytest.raises(ValueError, match="managed by their schedule form"):
            await ScheduleCommands().stop(task.id, name="edited outside schedule form")
        with pytest.raises(ValueError, match="signed morning brief schedule service"):
            await ScheduleCommands().reject_create(
                name="Unsigned brief",
                cron_expr="5 7 * * *",
                job_type="social.brief",
                payload={},
            )

    # A different owner in the same workspace cannot configure somebody else's schedule.
    with owner_scope(world, user_index=1), pytest.raises(PermissionError, match="schedule_denied"):
        await configure_schedule(
            tenant_id,
            user_id,
            local_time="07:05",
            timezone_name="Europe/Kirov",
            days=2,
            channel="inbox",
            now=before,
        )

    occurrence = task.next_run_at
    with tenant_scope(tenant_id):
        admission = await LegacyAdmission()._admit_task_run(
            task.id,
            now=occurrence + timedelta(seconds=1),
            expected_next_run_at=occurrence,
            scheduled=True,
            timezone_name="UTC",
        )
        assert admission is not None and admission["status"] == "enqueued"
        job = await Job.objects.get(id=admission["job"].id)
        assert job.payload["scheduled_for"] == occurrence.astimezone(UTC).isoformat()
        assert job.payload["signed_config"] == task.payload["signed_config"]
        assert verify_occurrence_token(
            job.payload["occurrence_token"],
            tenant_id=tenant_id,
            task_id=task.id,
            config_token=task.payload["signed_config"],
            scheduled_for=occurrence,
        )
        assert not verify_occurrence_token(
            job.payload["occurrence_token"],
            tenant_id=tenant_id,
            task_id=task.id,
            config_token=task.payload["signed_config"],
            scheduled_for=occurrence + timedelta(days=1),
        )

    with owner_scope(world):
        schedule = schedule_for_task(task)
        token = task.payload["signed_config"]
        first_id = await publish_dispatch(
            schedule,
            task_id=task.id,
            task_config_token=token,
            scheduled_for=occurrence,
        )
        repeated_id = await publish_dispatch(
            schedule,
            task_id=task.id,
            task_config_token=token,
            scheduled_for=occurrence,
        )
    from scripts.inspect_legacy_tasks import inventory

    assert first_id == repeated_id
    row = next(item for item in await inventory(tenant_id) if item["id"] == task.id)
    assert row["brief_events"] == row["brief_unresolved_deliveries"] == 1

    async with async_session_maker() as session:
        event_count = await session.scalar(select(Notification.id).where(Notification.id == first_id).limit(1))
        receipt_count = await session.scalar(
            select(NotificationReceipt.id).where(NotificationReceipt.notification_id == first_id).limit(1)
        )
        delivery_rows = list(
            (
                await session.scalars(
                    select(NotificationDelivery).where(NotificationDelivery.notification_id == first_id)
                )
            ).all()
        )
    assert event_count == first_id and receipt_count is not None
    assert len(delivery_rows) == 1 and delivery_rows[0].state == "pending"

    # Revoking the recipient membership blocks before any external transport.
    async with async_session_maker() as session, session.begin():
        membership = await session.scalar(
            select(TenantUser).where(
                TenantUser.tenant_id == tenant_id,
                TenantUser.user_id == user_id,
                TenantUser.channel == "web",
            )
        )
        membership.is_active = False
    with tenant_scope(tenant_id):
        result = await historical_brief_notifications.dispatch_pending(now=datetime.now(UTC) + timedelta(minutes=1))
    assert result["blocked"] == 1
    transport.assert_not_awaited()
    async with async_session_maker() as session:
        delivery = await session.scalar(
            select(NotificationDelivery).where(NotificationDelivery.notification_id == first_id)
        )
        assert delivery.state == "blocked"
        assert delivery.error_code == "recipient_or_task_unavailable"

    async with async_session_maker() as session, session.begin():
        membership = await session.scalar(
            select(TenantUser).where(
                TenantUser.tenant_id == tenant_id,
                TenantUser.user_id == user_id,
                TenantUser.channel == "web",
            )
        )
        membership.is_active = True

    # A fresh occurrence reauthorizes its signed frozen window, sends once via
    # the existing D18 transport, and becomes terminal after acknowledgment.
    next_occurrence = occurrence + timedelta(days=1)
    with owner_scope(world):
        second_id = await publish_dispatch(
            schedule,
            task_id=task.id,
            task_config_token=task.payload["signed_config"],
            scheduled_for=next_occurrence,
        )
    assert second_id != first_id
    monkeypatch.setattr(historical_brief_notifications, "_telegram_recipient", AsyncMock(return_value="verified-chat"))
    dispatch_now = datetime.now(UTC) + timedelta(minutes=1)
    with tenant_scope(tenant_id):
        sent = await historical_brief_notifications.dispatch_pending(now=dispatch_now)
        repeated = await historical_brief_notifications.dispatch_pending(now=dispatch_now + timedelta(minutes=1))
    assert sent["sent"] == 1
    assert repeated["sent"] == 0
    transport.assert_awaited_once()
    async with async_session_maker() as session:
        delivered = await session.scalar(
            select(NotificationDelivery).where(NotificationDelivery.notification_id == second_id)
        )
        assert delivered.state == "sent" and delivered.sent_at is not None

    row = next(item for item in await inventory(tenant_id) if item["id"] == task.id)
    assert row["brief_events"] == 2 and row["brief_unresolved_deliveries"] == 0


async def test_brief_handoff_during_preview_preserves_window_for_current_schedule(brief_world, monkeypatch):
    from app.services.social import brief_schedule
    from tests.shared import legacy_brief_signing
    from tests.shared.legacy_brief_dispatch import handle_social_brief

    tenant_id, user_id = brief_world.tenants[0].id, brief_world.users[0].id
    before = datetime(2026, 1, 5, tzinfo=UTC)
    monkeypatch.setattr(settings, "SECRET_KEY", "brief-handoff-test")
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://brief.example.test")
    prepare = legacy_brief_signing.prepare_dispatch

    async def configure(local_time, channel):
        with owner_scope(brief_world):
            return await configure_schedule(
                tenant_id,
                user_id,
                local_time=local_time,
                timezone_name="UTC",
                channel=channel,
                notify_confirmed=channel == "telegram",
                now=before,
            )

    async def execute(task):
        token = task.payload["signed_config"]
        payload = {
            **task.payload,
            "agent_task_id": task.id,
            "scheduled_for": task.next_run_at.isoformat(),
            "occurrence_token": brief_schedule.occurrence_token(tenant_id, task.id, token, task.next_run_at),
        }
        with tenant_scope(tenant_id):
            return await handle_social_brief(payload, load_task=lambda task_id: schedule_rows.get(id=task_id))

    old = await configure("07:05", "telegram")

    async def reconfigure(*args, **kwargs):
        prepared = await prepare(*args, **kwargs)
        await configure("07:15", "inbox")
        return prepared

    with monkeypatch.context() as patch:
        patch.setattr(legacy_brief_signing, "prepare_dispatch", reconfigure)
        assert await execute(old) == {"status": "skipped", "reason": "schedule_changed"}

    async with async_session_maker() as session:
        current = await session.get(AgentTask, old.id)
        assert current.payload != old.payload
        assert await session.scalar(select(Notification.id).where(Notification.tenant_id == tenant_id)) is None
        assert (
            await session.scalar(select(NotificationDelivery.id).where(NotificationDelivery.tenant_id == tenant_id))
            is None
        )

    result = await execute(current)
    assert result["status"] == "queued" and await execute(current) == result
    async with async_session_maker() as session:
        event = await session.get(Notification, result["notification_id"])
        assert brief_schedule.report_window_from_message(event, task=current, user_id=user_id)
        assert brief_schedule.report_window_from_message(event, task=old, user_id=user_id) is None
        assert (
            await session.scalar(select(NotificationDelivery.id).where(NotificationDelivery.tenant_id == tenant_id))
            is None
        )


@pytest.fixture
async def brief_cursor(brief_world, monkeypatch):
    from scripts.rehearse_task_fence import _check_target
    from tests.shared import legacy_brief_handoff

    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("private socket-only signed brief rehearsal")
    monkeypatch.setattr(settings, "SECRET_KEY", "brief-cursor-test")
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://brief.example.test")
    async with async_session_maker() as db, db.begin():
        await _check_target(db)
        await db.execute(
            text(
                """
            CREATE TABLE t12_drill.brief_cursor (
                tenant_id integer NOT NULL,
                task_id integer PRIMARY KEY REFERENCES t12_drill.agent_tasks(id),
                token text NOT NULL,
                original_due timestamptz NOT NULL,
                due timestamptz NOT NULL,
                job_id integer UNIQUE REFERENCES t12_drill.jobs(id),
                CHECK ((job_id IS NULL AND due = original_due) OR (job_id IS NOT NULL AND due > original_due))
            )
        """
            )
        )
        await db.execute(
            text(
                """
            CREATE FUNCTION t12_drill.fence_brief() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_TABLE_NAME='agent_tasks' THEN
                    IF EXISTS (SELECT 1 FROM t12_drill.brief_cursor WHERE task_id=OLD.id)
                    THEN RAISE EXCEPTION 'brief identity fenced' USING ERRCODE='23514'; END IF;
                ELSIF EXISTS (SELECT 1 FROM t12_drill.brief_cursor
                              WHERE task_id=NEW.agent_task_id AND job_id IS DISTINCT FROM NEW.id)
                THEN RAISE EXCEPTION 'brief admission fenced' USING ERRCODE='23514'; END IF;
                RETURN NEW;
            END $$
        """
            )
        )
        await db.execute(
            text(
                """
            CREATE TRIGGER brief_identity BEFORE UPDATE OF next_run_at, payload, cron_expr, job_type, is_active
            ON t12_drill.agent_tasks FOR EACH ROW EXECUTE FUNCTION t12_drill.fence_brief()
        """
            )
        )
        await db.execute(
            text(
                """
            CREATE CONSTRAINT TRIGGER brief_admission AFTER INSERT ON t12_drill.jobs
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION t12_drill.fence_brief()
        """
            )
        )
    try:
        yield legacy_brief_handoff
    finally:
        async with async_session_maker() as db, db.begin():
            await _check_target(db)
            await db.execute(text("DROP TRIGGER brief_admission ON t12_drill.jobs"))
            await db.execute(text("DROP TRIGGER brief_identity ON t12_drill.agent_tasks"))
            await db.execute(text("DROP FUNCTION t12_drill.fence_brief()"))
            await db.execute(text("DROP TABLE t12_drill.brief_cursor"))


@pytest.mark.parametrize("channel,ack", [("inbox", None), ("telegram", True), ("telegram", False)])
async def test_brief_cursor_owns_one_signed_window(brief_world, brief_cursor, channel, ack, monkeypatch):
    import asyncio

    from sqlalchemy.exc import IntegrityError

    from app.models.managers.job_manager import JobManager
    from app.services.notifications.inbox import PersonalInbox
    from app.services.social.brief_schedule import next_occurrence
    from tests.shared.legacy_brief_dispatch import execute_comparison_job
    from tests.shared.legacy_enqueue import enqueue_legacy_job, tick_tenant

    world = brief_world
    tenant, recipient = world.tenants[0].id, world.users[0].id
    send = AsyncMock(return_value={"telegram": {"success": ack}})
    monkeypatch.setattr(historical_brief_notifications, "_telegram_recipient", AsyncMock(return_value="verified-chat"))
    monkeypatch.setattr(messenger_service, "send_notification", send)
    with owner_scope(world):
        task = await configure_schedule(
            tenant,
            recipient,
            local_time="07:05",
            timezone_name="Europe/Kirov",
            days=3,
            channel=channel,
            notify_confirmed=channel == "telegram",
            now=datetime.now(UTC) - timedelta(days=3),
        )
        due = task.next_run_at
        schedule = schedule_for_task(task)
    with owner_scope(world, user_index=1):
        with pytest.raises(PermissionError):
            await brief_cursor.transfer(task.id)
    with owner_scope(world):
        assert await brief_cursor.transfer(task.id) == due
        assert await brief_cursor.transfer(task.id, reverse=True) == due
        assert await brief_cursor.transfer(task.id) == due
    with tenant_scope(world.tenants[1].id):
        with pytest.raises(RuntimeError, match="active_brief_required"):
            await brief_cursor.admit(task.id, due)
    with tenant_scope(tenant):
        with pytest.raises(IntegrityError):
            async with async_session_maker() as db, db.begin():
                (await db.get(AgentTask, task.id)).next_run_at = due
        with pytest.raises(IntegrityError):
            await enqueue_legacy_job("social.brief", task.payload, agent_task_id=task.id)
        first, second, old = await asyncio.gather(
            brief_cursor.admit(task.id, due), brief_cursor.admit(task.id, due), tick_tenant(tenant)
        )
        assert old["enqueued"] == 0
        (job_id,) = [value for value in (first, second) if value is not None]
        assert (
            await LegacyAdmission()._admit_task_run(
                task.id, scheduled=True, now=datetime.now(UTC), expected_next_run_at=due, timezone_name="UTC"
            )
            is None
        )
    with owner_scope(world):
        with pytest.raises(RuntimeError, match="drain_required"):
            await brief_cursor.transfer(task.id, reverse=True)
    await execute_comparison_job(await JobManager.claim_job(job_id))
    async with async_session_maker() as db:
        job = await db.get(Job, job_id)
        assert job.status == "done" and job.result["status"] == "queued"
        assert job.payload["scheduled_for"] == due.isoformat()
        event = (
            await db.scalars(
                select(Notification).filter_by(tenant_id=tenant, related_entity_type="social_morning_brief")
            )
        ).one()
        assert event.id == job.result["notification_id"] and event.related_entity_id == task.id
        assert (await db.scalars(select(Job.id).filter_by(agent_task_id=task.id))).one() == job_id
    expected = next_occurrence(schedule, after=job.run_at)
    with owner_scope(world):
        destination = await PersonalInbox(world.users[0]).destination(event)
        assert destination and "days=3" in destination
        send.assert_not_awaited()
        if channel == "telegram":
            with pytest.raises(RuntimeError, match="delivery_unconfirmed"):
                await brief_cursor.transfer(task.id, reverse=True)
            now = datetime.now(UTC) + timedelta(minutes=1)
            dispatched = await historical_brief_notifications.dispatch_pending(now=now)
            assert dispatched["sent" if ack else "unknown"] == 1
            if not ack:
                with pytest.raises(RuntimeError, match="delivery_unconfirmed"):
                    await brief_cursor.transfer(task.id, reverse=True)
        if ack is not False:
            assert await brief_cursor.transfer(task.id, reverse=True) == expected
            assert await PersonalInbox(world.users[0]).destination(event) == destination
            assert (await tick_tenant(tenant, now=job.run_at))["enqueued"] == 0
        if channel == "telegram":
            later = await historical_brief_notifications.dispatch_pending(now=now + timedelta(minutes=5))
            assert later["sent"] == 0
            send.assert_awaited_once()
        else:
            send.assert_not_awaited()
    async with async_session_maker() as db:
        alias = await db.get(AgentTask, task.id)
        assert alias.is_active and alias.payload == task.payload
        assert alias.next_run_at == (None if ack is False else expected)


async def test_brief_cursor_refuses_drift_and_preserves_old_due(brief_world, brief_cursor):
    with owner_scope(brief_world):
        task = await configure_schedule(
            brief_world.tenants[0].id, brief_world.users[0].id, local_time="07:05", timezone_name="UTC"
        )
        drift = task.next_run_at + timedelta(minutes=1)
        async with async_session_maker() as db, db.begin():
            (await db.get(AgentTask, task.id)).next_run_at = drift
        with pytest.raises(RuntimeError, match="invalid_brief_due"):
            await brief_cursor.transfer(task.id)
        async with async_session_maker() as db:
            assert (await db.get(AgentTask, task.id)).next_run_at == drift
            assert not await db.scalar(text("SELECT count(*) FROM t12_drill.brief_cursor"))
