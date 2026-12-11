"""Isolated PostgreSQL acceptance tests for P22-T15 commitments-to-tasks, reminders, filters, calendar, and reply."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.jobs.job_handlers import planner_reminders as planner_reminders_job
from app.models.actions import BusinessCommand
from app.models.communications.message import MessageThread, UnifiedMessage
from app.models.communications.outbox import OutboxMessage, OutboxReplyEvidence
from app.models.contacts import Contact, ContactIdentity
from app.models.integrations.connection import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.notifications import Notification, NotificationDelivery
from app.models.planner import Task, TaskDecision, TaskDecisionLink
from app.services.communications import reply as reply_mod
from app.services.communications.commitments import (
    COMMITMENT_CAPABILITY,
    COMMITMENT_NOTIFICATION_TYPE,
    CommitmentDateConfirmationRequired,
    CommitmentDismissedError,
    commitment_service,
)
from app.services.communications.followups import STATUS_CONFIRMED, STATUS_DISMISSED, STATUS_SNOOZED
from app.services.contacts.identity import identity_index
from app.services.notifications import reminders as reminders_mod
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.contracts import TaskReschedule
from app.services.workspace import task_hub as task_hub_svc
from app.services.workspace import task_surface as task_surface_svc
from app.services.workspace.task_queries import task_page

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

UTC = timezone.utc


async def _seed_email_thread(
    workspace,
    *,
    subject: str = "Выслать договор на согласование",
    sender_email: str = "client@example.invalid",
    counterparty: str = "ООО Ромашка",
    now: datetime | None = None,
):
    """Seed one isolated WorkspaceConnection + Contact + ContactIdentity + MessageThread + UnifiedMessage."""
    ts = now or datetime.now(UTC)
    tenant_id = workspace.tenants[0].id
    tag = uuid4().hex[:10]
    async with async_session_maker() as session, session.begin():
        conn = WorkspaceConnection(
            tenant_id=tenant_id,
            owner_user_id=workspace.user.id,
            schema_version=1,
            provider_id="yandex_mail",
            platform="email",
            auth_method="app_password",
            account_key=f"p22t15-{tag}",
            label="Рабочая почта",
            is_active=True,
            state="verified",
            config={"account_login": "owner@example.invalid"},
        )
        session.add(conn)
        await session.flush()

        session.add(
            WorkspaceConnectionSecret(
                connection_id=conn.id,
                secret_encrypted="synthetic-encrypted-secret",
            )
        )

        contact = Contact(
            tenant_id=tenant_id,
            display_name_encrypted=counterparty,
            preferred_channel="email",
            last_active_channel="email",
            last_active_at=ts,
        )
        session.add(contact)
        await session.flush()

        identity = ContactIdentity(
            tenant_id=tenant_id,
            contact_id=contact.id,
            connection_id=conn.id,
            kind="email",
            value_encrypted=sender_email,
            blind_index=identity_index("email", sender_email),
            verified=True,
        )
        session.add(identity)

        thread = MessageThread(
            tenant_id=tenant_id,
            connection_id=conn.id,
            contact_id=contact.id,
            channel="email",
            thread_key=f"thread-{tag}",
            subject_encrypted=subject,
            participants_encrypted=f'["{sender_email}"]',
            last_message_at=ts,
            message_count=1,
            unread_count=1,
            is_archived=False,
        )
        session.add(thread)
        await session.flush()

        msg = UnifiedMessage(
            tenant_id=tenant_id,
            connection_id=conn.id,
            contact_id=contact.id,
            thread_id=thread.id,
            channel="email",
            original_id=f"orig-{tag}",
            direction="inbound",
            sent_at=ts,
            received_at=ts,
            subject_encrypted=subject,
            sender_encrypted=sender_email,
            recipient_encrypted="owner@example.invalid",
            is_read=False,
            is_archived=False,
            is_hidden=False,
        )
        session.add(msg)
        await session.flush()
        return {
            "connection_id": conn.id,
            "contact_id": contact.id,
            "identity_id": identity.id,
            "thread_id": thread.id,
            "message_id": msg.id,
        }


async def test_commitment_approval_idempotency_and_intersecting_filters(workspace):
    """Imprecise due is blocked; explicit approval creates 1 canonical Task + 1 reminder; filters intersect."""
    tz_name = "Europe/Moscow"
    today_msk = datetime.now(ZoneInfo(tz_name)).date()
    now = datetime.now(UTC)
    seeded = await _seed_email_thread(
        workspace,
        subject="Пришлём обновлённый договор в начале следующей недели",
        now=now,
    )

    with workspace.scope():
        # 1. Imprecise phrasing must fail closed and create zero rows
        async with async_session_maker() as session, session.begin():
            with pytest.raises(CommitmentDateConfirmationRequired):
                await commitment_service.approve_proposal(
                    session,
                    source_kind="message",
                    source_id=seeded["message_id"],
                    thread_id=seeded["thread_id"],
                    due_text="в начале следующей недели",
                    timezone_name=tz_name,
                    reminder_channel="telegram",
                    now=now,
                )

        # 2. Explicit human date approves into 1 canonical Task + TaskDecision(accepted) + 1 reminder
        async with async_session_maker() as session, session.begin():
            approved = await commitment_service.approve_proposal(
                session,
                source_kind="message",
                source_id=seeded["message_id"],
                thread_id=seeded["thread_id"],
                title="Прислать обновлённый договор ООО Ромашка",
                due_date=today_msk,
                timezone_name=tz_name,
                reminder_channel="telegram",
                now=now,
            )
        assert approved["created"] is True
        assert approved["idempotent_replay"] is False
        assert approved["state"] == STATUS_CONFIRMED
        task_id = approved["task_id"]

        # 3. Approving the exact same source commitment twice is strictly idempotent (1 task, 1 reminder)
        async with async_session_maker() as session, session.begin():
            replay = await commitment_service.approve_proposal(
                session,
                source_kind="message",
                source_id=seeded["message_id"],
                thread_id=seeded["thread_id"],
                title="Прислать обновлённый договор ООО Ромашка",
                due_date=today_msk,
                timezone_name=tz_name,
                reminder_channel="telegram",
                now=now,
            )
        assert replay["idempotent_replay"] is True
        assert replay["task_id"] == task_id
        assert replay["reminder"]["notification_id"] == approved["reminder"]["notification_id"]

        # 4. Also create an ordinary non-commitment task due today to verify filter intersection
        plain_task = await task_service.create(
            CreateTask(title="Обычная задача на сегодня", due_date=today_msk, timezone=tz_name)
        )

        # 5. Intersecting `commitments` + `today` returns ONLY the approved commitment
        page = await task_page(
            scope="mine",
            filters=("commitments", "today"),
            timezone_name=tz_name,
            now=now,
        )
        ids = [item["id"] for item in page["items"]]
        assert task_id in ids
        assert plain_task.id not in ids

        async with async_session_maker() as session:

            hub_page = await task_hub_svc.task_list(
                scope="mine",
                filters=("commitments", "today"),
                timezone_name=tz_name,
                now=now,
            )
            hub_ids = [item["id"] for item in hub_page["items"]]
            assert task_id in hub_ids
            assert plain_task.id not in hub_ids
            matched = next(item for item in hub_page["items"] if item["id"] == task_id)
            assert matched["is_commitment"] is True

            # Verify exact DB row counts: 1 command, 1 accepted decision, 1 decision link, 1 notification, 1 delivery
            tenant_id = workspace.tenants[0].id
            assert (
                await session.scalar(
                    select(func.count(BusinessCommand.id)).where(
                        BusinessCommand.tenant_id == tenant_id,
                        BusinessCommand.capability == COMMITMENT_CAPABILITY,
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
                    select(func.count(Notification.id)).where(
                        Notification.tenant_id == tenant_id,
                        Notification.related_entity_type == COMMITMENT_NOTIFICATION_TYPE,
                        Notification.related_entity_id == task_id,
                    )
                )
                == 1
            )
            assert (
                await session.scalar(
                    select(func.count(NotificationDelivery.id)).where(
                        NotificationDelivery.tenant_id == tenant_id,
                        NotificationDelivery.notification_id == approved["reminder"]["notification_id"],
                    )
                )
                == 1
            )


async def test_dismissed_commitment_creates_nothing_and_never_resurrects(workspace):
    """Rejecting records dismissal, creates zero tasks/reminders, and never resurrects on re-propose."""
    now = datetime.now(UTC)
    seeded = await _seed_email_thread(workspace, subject="Отправим коммерческое предложение завтра", now=now)
    tenant_id = workspace.tenants[0].id

    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            rejected = await commitment_service.reject_proposal(
                session,
                source_kind="message",
                source_id=seeded["message_id"],
                thread_id=seeded["thread_id"],
                reason="Уже согласовано устно",
                now=now,
            )
        assert rejected["state"] == STATUS_DISMISSED

        async with async_session_maker() as session, session.begin():
            reproposed = await commitment_service.propose_from_source(
                session,
                source_kind="message",
                source_id=seeded["message_id"],
                thread_id=seeded["thread_id"],
                proposed_due_text="2026-06-01",
                now=now,
            )
        assert reproposed["state"] == STATUS_DISMISSED
        assert reproposed["resurrected"] is False
        assert reproposed["task_id"] is None

        async with async_session_maker() as session, session.begin():
            with pytest.raises(CommitmentDismissedError):
                await commitment_service.approve_proposal(
                    session,
                    source_kind="message",
                    source_id=seeded["message_id"],
                    thread_id=seeded["thread_id"],
                    due_date=date(2026, 6, 1),
                    now=now,
                )

        async with async_session_maker() as session:
            assert await session.scalar(select(func.count(Task.id)).where(Task.tenant_id == tenant_id)) == 0
            assert (
                await session.scalar(
                    select(func.count(Notification.id)).where(
                        Notification.tenant_id == tenant_id,
                        Notification.related_entity_type == COMMITMENT_NOTIFICATION_TYPE,
                    )
                )
                == 0
            )


async def test_quiet_hours_dispatch_escalation_and_honest_channel_gap(workspace, monkeypatch):
    """Quiet hours reschedule; +24h escalation is attempt 2 (1 task); unavailable channel is blocked."""
    tz_name = "Europe/Moscow"
    zone = ZoneInfo(tz_name)
    # Pick a date 2 days in the future so NotificationReceipt.objects.publish expiry is well ahead of wall clock
    target_day = (datetime.now(zone) + timedelta(days=2)).date()
    due_quiet_local = datetime(target_day.year, target_day.month, target_day.day, 22, 30, tzinfo=zone)
    due_quiet_utc = due_quiet_local.astimezone(UTC)
    expected_morning_local = datetime(target_day.year, target_day.month, target_day.day, 8, 0, tzinfo=zone) + timedelta(
        days=1
    )
    expected_morning_utc = expected_morning_local.astimezone(UTC)

    seeded_tg = await _seed_email_thread(workspace, subject="Созвониться по поставке", now=datetime.now(UTC))
    seeded_email = await _seed_email_thread(workspace, subject="Проверить счёт по email", now=datetime.now(UTC))
    tenant_id = workspace.tenants[0].id

    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            approved_tg = await commitment_service.approve_proposal(
                session,
                source_kind="message",
                source_id=seeded_tg["message_id"],
                thread_id=seeded_tg["thread_id"],
                due_at=due_quiet_utc,
                timezone_name=tz_name,
                reminder_channel="telegram",
                now=due_quiet_utc - timedelta(hours=2),
            )
            approved_email = await commitment_service.approve_proposal(
                session,
                source_kind="message",
                source_id=seeded_email["message_id"],
                thread_id=seeded_email["thread_id"],
                due_at=expected_morning_utc + timedelta(hours=2),
                timezone_name=tz_name,
                reminder_channel="email",
                now=due_quiet_utc - timedelta(hours=2),
            )

        # Quiet hours rescheduled initial attempt to 08:00 MSK next morning
        assert approved_tg["reminder"]["rescheduled_for_quiet_hours"] is True
        assert approved_tg["reminder"]["scheduled_at"] == expected_morning_utc

        # Email channel honestly reported as blocked gap (never silently skipped)
        assert approved_email["reminder"]["delivery_state"] == "blocked"
        assert approved_email["reminder"]["error_code"] == "email_channel_unavailable"

        # Dispatch telegram attempt 1 outside quiet hours with production-shaped transport mock
        send_mock = AsyncMock(return_value={"telegram": {"success": True}})
        monkeypatch.setattr(reminders_mod.messenger_service, "send_notification", send_mock)
        monkeypatch.setattr(
            reminders_mod.reminder_notifications,
            "_telegram_recipient",
            AsyncMock(return_value="99001122"),
        )
        dispatch_time = expected_morning_utc + timedelta(minutes=5)
        counts = await reminders_mod.reminder_notifications.dispatch_pending(now=dispatch_time)
        assert counts["sent"] == 1
        assert send_mock.await_count == 1

        # Simulate attempt 1 having been sent 25h ago, then run the production reminder job handler
        async with async_session_maker() as session, session.begin():
            dlv1 = await session.get(NotificationDelivery, approved_tg["reminder"]["delivery_id"])
            assert dlv1 is not None
            assert dlv1.state == "sent"
            dlv1.sent_at = datetime.now(UTC) - timedelta(hours=25)
            await session.flush()

        job_run_1 = await planner_reminders_job.handle_planner_reminders({"limit": 20})
        job_run_2 = await planner_reminders_job.handle_planner_reminders({"limit": 20})
        assert job_run_1["escalations"] == {"scheduled": 1, "already_escalated": 0}
        assert job_run_2["escalations"] == {"scheduled": 0, "already_escalated": 1}

        async with async_session_maker() as session:
            notifs = list(
                (
                    await session.scalars(
                        select(Notification)
                        .where(
                            Notification.tenant_id == tenant_id,
                            Notification.related_entity_type == COMMITMENT_NOTIFICATION_TYPE,
                            Notification.related_entity_id == approved_tg["task_id"],
                        )
                        .order_by(Notification.id.asc())
                    )
                ).all()
            )
            assert len(notifs) == 2
            assert notifs[0].dedup_key.endswith(":attempt:1")
            assert notifs[1].dedup_key.endswith(":attempt:2")
            dlv2 = await session.scalar(
                select(NotificationDelivery).where(NotificationDelivery.notification_id == notifs[1].id)
            )
            assert dlv2 is not None
            assert dlv2.state in {"pending", "sent"}
            dlv2_next = dlv2.next_attempt_at
            dlv2_state = dlv2.state

        if dlv2_state == "pending":
            esc_dispatch = await reminders_mod.reminder_notifications.dispatch_pending(
                now=dlv2_next + timedelta(minutes=1)
            )
            assert esc_dispatch["sent"] == 1


async def test_citation_live_permission_refusal_and_unavailable_source_resilience(workspace):
    """Citation checks live source permissions and degrades cleanly when source is deleted or revoked."""
    now = datetime.now(UTC)
    seeded = await _seed_email_thread(workspace, subject="Секретное коммерческое предложение", now=now)
    tenant_id = workspace.tenants[0].id

    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            approved = await commitment_service.approve_proposal(
                session,
                source_kind="message",
                source_id=seeded["message_id"],
                thread_id=seeded["thread_id"],
                due_date=date(2026, 6, 15),
                timezone_name="Europe/Moscow",
                now=now,
            )
        task_id = approved["task_id"]

        # Share task with workspace so other_user can view the task itself
        async with async_session_maker() as session, session.begin():
            row = await session.get(Task, task_id)
            row.visibility = "workspace"
            await session.flush()

        # 1. Owner with comms.message VIEW sees available citation & can reply
        async with async_session_maker() as session:
            owner_cit = await commitment_service.resolve_citation(session, task_id)
        assert owner_cit["is_commitment"] is True
        assert owner_cit["citation_status"] == "available"
        assert owner_cit["citation_href"] is not None
        assert owner_cit["can_reply"] is True

    # 2. User without comms.message VIEW sees explicit refusal (no leak of link/reply)
    restricted_grants = frozenset(
        pair for pair in workspace_grants("viewer") if pair[0] not in {"unifiedmessage", "contact"}
    )
    with tenant_scope(tenant_id), permission_scope(workspace.other_user, member_grants=restricted_grants):
        async with async_session_maker() as session:
            denied_cit = await commitment_service.resolve_citation(session, task_id)
    assert denied_cit["is_commitment"] is True
    assert denied_cit["citation_status"] == "permission_denied"
    assert denied_cit["citation_href"] is None
    assert denied_cit["can_reply"] is False
    assert denied_cit["refusal_reason"]

    # 3. Revoking connection or marking source message unavailable degrades cleanly
    with workspace.scope():
        for revoked_state in ("reauth", "error", "disabled"):
            async with async_session_maker() as session, session.begin():
                conn = await session.get(WorkspaceConnection, seeded["connection_id"])
                conn.state = revoked_state
                await session.flush()
            async with async_session_maker() as session:
                revoked_cit = await commitment_service.resolve_citation(session, task_id)
            assert revoked_cit["citation_status"] == "source_unavailable", f"state={revoked_state}"
            assert revoked_cit["can_reply"] is False
            assert revoked_cit["unavailable_reason"]

        async with async_session_maker() as session, session.begin():
            conn = await session.get(WorkspaceConnection, seeded["connection_id"])
            conn.state = "verified"
            msg = await session.get(UnifiedMessage, seeded["message_id"])
            msg.unavailable_at = now
            await session.flush()
        async with async_session_maker() as session:
            deleted_cit = await commitment_service.resolve_citation(session, task_id)
        assert deleted_cit["citation_status"] == "source_unavailable"
        assert deleted_cit["can_reply"] is False


async def test_calendar_distinguishes_commitment_and_skips_calendar_recurrence_rows(workspace):
    """Calendar shows commitment as `Договорённость` and excludes `recurrence_source='calendar'` rows."""
    tz_name = "Europe/Moscow"
    target_date = date(2026, 6, 18)
    now = datetime.now(UTC)
    seeded = await _seed_email_thread(workspace, subject="Отправить акт сверки", now=now)

    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            approved = await commitment_service.approve_proposal(
                session,
                source_kind="message",
                source_id=seeded["message_id"],
                thread_id=seeded["thread_id"],
                title="Акт сверки ООО Ромашка",
                due_date=target_date,
                timezone_name=tz_name,
                now=now,
            )
        commitment_task_id = approved["task_id"]

        # Create a calendar-owned task that MUST NOT be duplicated in calendar_view
        cal_owned = await task_service.create(
            CreateTask(title="Синхронизированное событие календаря", due_date=target_date, timezone=tz_name)
        )
        async with async_session_maker() as session, session.begin():
            row = await session.get(Task, cal_owned.id)
            row.recurrence_source = "calendar"
            await session.flush()

        data = await task_surface_svc.calendar_view(timezone_name=tz_name, year=2026, month=6)
        providers = {p["kind"]: p for p in data["providers"]}
        planner_items = providers["planner"]["items"]

        commitment_items = [it for it in planner_items if it.get("canonical_task_id") == commitment_task_id]
        assert len(commitment_items) == 1
        assert commitment_items[0]["kind"] == "commitment_deadline"
        assert commitment_items[0]["kind_label"] == "Договорённость"
        assert commitment_items[0]["date"] == "2026-06-18"

        # Calendar-owned task must never be duplicated in planner provider
        assert all(it.get("canonical_task_id") != cal_owned.id for it in planner_items)


async def test_open_reply_draft_creates_outbox_draft_without_sending(workspace, monkeypatch):
    """Replying from a commitment task creates an Outbox reply draft linked to the source thread without sending."""
    now = datetime.now(UTC)
    seeded = await _seed_email_thread(workspace, subject="Уточнить сроки поставки", now=now)
    tenant_id = workspace.tenants[0].id

    monkeypatch.setattr(
        reply_mod,
        "_read_origin_headers",
        lambda _conn, _secret, _inbound: reply_mod.ReplyHeaders(
            in_reply_to="<orig-msg-1@example.invalid>",
            references=("<orig-msg-1@example.invalid>",),
        ),
    )

    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            approved = await commitment_service.approve_proposal(
                session,
                source_kind="message",
                source_id=seeded["message_id"],
                thread_id=seeded["thread_id"],
                due_date=date(2026, 6, 20),
                timezone_name="Europe/Moscow",
                now=now,
            )

        async with async_session_maker() as session, session.begin():
            res = await commitment_service.open_reply_draft(
                session,
                task_id=approved["task_id"],
                subject="Re: Уточнить сроки поставки",
                body="Подтверждаем отгрузку 20 июня.",
                timezone_name="Europe/Moscow",
            )
        assert res["requires_outbox_approval"] is True
        assert res["sent"] is False
        assert res["dispatched"] is False
        assert res["scheduled"] is False
        draft_id = res["draft"]["id"]

        async with async_session_maker() as session:
            outbox_row = await session.get(OutboxMessage, draft_id)
            assert outbox_row is not None
            assert outbox_row.tenant_id == tenant_id
            assert outbox_row.state == "validated"
            assert outbox_row.scheduled_at is None
            assert outbox_row.approved_by is None
            ev = await session.scalar(
                select(OutboxReplyEvidence).where(
                    OutboxReplyEvidence.tenant_id == tenant_id,
                    OutboxReplyEvidence.outbox_message_id == draft_id,
                )
            )
            assert ev is not None
            assert ev.thread_id == seeded["thread_id"]
            assert ev.inbound_message_id == seeded["message_id"]


async def test_snooze_and_canonical_due_edit_reschedule_commitment_reminder(workspace):
    """Both explicit snooze and canonical due-date edit reach `snoozed`, block old delivery, and schedule new one."""
    tz_name = "Europe/Moscow"
    zone = ZoneInfo(tz_name)
    base_day = (datetime.now(zone) + timedelta(days=2)).date()
    snooze_day = base_day + timedelta(days=3)
    edited_day = base_day + timedelta(days=6)
    now = datetime.now(UTC)
    seeded = await _seed_email_thread(workspace, subject="Отправить счёт после уточнения реквизитов", now=now)
    tenant_id = workspace.tenants[0].id

    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            approved = await commitment_service.approve_proposal(
                session,
                source_kind="message",
                source_id=seeded["message_id"],
                thread_id=seeded["thread_id"],
                due_date=base_day,
                timezone_name=tz_name,
                reminder_channel="telegram",
                now=now,
            )
        task_id = approved["task_id"]
        delivery_1_id = approved["reminder"]["delivery_id"]

        # 1. Explicit snooze_commitment blocks delivery 1 and creates a new pending delivery for snooze_day
        async with async_session_maker() as session, session.begin():
            snoozed = await commitment_service.snooze_commitment(
                session,
                task_id,
                expected_version=approved["task"].version,
                snooze_until_date=snooze_day,
                timezone_name=tz_name,
                now=now,
            )
        assert snoozed["state"] == STATUS_SNOOZED
        assert snoozed["task"].due_date == snooze_day
        delivery_2_id = snoozed["reminder"]["delivery_id"]
        assert delivery_2_id != delivery_1_id

        async with async_session_maker() as session:
            d1 = await session.get(NotificationDelivery, delivery_1_id)
            d2 = await session.get(NotificationDelivery, delivery_2_id)
            assert d1.state == "blocked"
            assert d1.error_code == "commitment_snoozed"
            assert d2.state == "pending"
            cit = await commitment_service.resolve_citation(session, task_id)
            assert cit["state"] == STATUS_SNOOZED

        # 2. Editing due_date through canonical task_service.reschedule ALSO blocks delivery 2 and schedules delivery 3
        updated_task = await task_service.reschedule(
            task_id,
            TaskReschedule(
                expected_version=snoozed["task"].version,
                scope="occurrence",
                due_date=edited_day,
                timezone=tz_name,
            ),
        )
        assert updated_task.due_date == edited_day

        async with async_session_maker() as session:
            d2_after = await session.get(NotificationDelivery, delivery_2_id)
            assert d2_after.state == "blocked"
            assert d2_after.error_code == "commitment_snoozed"
            pending_deliveries = list(
                (
                    await session.scalars(
                        select(NotificationDelivery)
                        .join(Notification, Notification.id == NotificationDelivery.notification_id)
                        .where(
                            NotificationDelivery.tenant_id == tenant_id,
                            NotificationDelivery.state == "pending",
                            Notification.related_entity_type == COMMITMENT_NOTIFICATION_TYPE,
                            Notification.related_entity_id == task_id,
                        )
                    )
                ).all()
            )
            assert len(pending_deliveries) == 1
            assert pending_deliveries[0].id not in {delivery_1_id, delivery_2_id}
