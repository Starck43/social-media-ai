"""DB-exempt unit tests for P22-T15 commitments-to-tasks, reminders, filters, calendar, and web UI."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import jinja2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.access_catalog import workspace_grants
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.services.commands.approval_inbox import CAPABILITY_LABELS_RU, UNSUPPORTED_CAPABILITY_REASONS
from app.services.commands.registry import CAPABILITY_REGISTRY
from app.services.communications.commitments import (
    COMMITMENT_CAPABILITY,
    COMMITMENT_NOTIFICATION_TYPE,
    CommitmentDateConfirmationRequired,
    CommitmentDismissedError,
    CommitmentPermissionDenied,
    CommitmentService,
    CommitmentSourceUnavailable,
    build_commitment_proposal,
    commitment_citation_ref,
    commitment_idempotency_key,
    commitment_state_from_records,
    compute_commitment_reminder_schedule,
    parse_explicit_due,
)
from app.services.communications.followups import (
    STATUS_COMPLETED,
    STATUS_CONFIRMED,
    STATUS_DISMISSED,
    STATUS_LABELS,
    STATUS_PENDING,
    STATUS_REQUIRES_CONFIRMATION,
    STATUS_SNOOZED,
)
from app.services.communications.triage import PROPOSAL_FOLLOWUP, TRIAGE_NEEDS_REPLY, build_thread_proposals
from app.services.notifications import reminders as reminders_mod
from app.services.notifications.inbox import PersonalInbox
from app.services.workspace import task_surface as task_surface_svc
from app.web import communications as web_communications
from app.web import task_surface as web_task_surface
from app.web.deps import templates as app_templates

UTC = timezone.utc


class _FakeSession:
    def __init__(self, *, scalar_values=None, execute_rows=None, get_values=None):
        self._scalar_values = list(scalar_values or [])
        self._execute_rows = list(execute_rows or [])
        self._get_values = dict(get_values or {})
        self.added = []
        self.flushed = 0

    async def scalar(self, *_args, **_kwargs):
        return self._scalar_values.pop(0) if self._scalar_values else None

    async def scalars(self, *_args, **_kwargs):
        rows = self._execute_rows.pop(0) if self._execute_rows else []

        class _Scalars:
            def all(self):
                return rows

        return _Scalars()

    async def execute(self, *_args, **_kwargs):
        rows = self._execute_rows.pop(0) if self._execute_rows else []

        class _Res:
            def all(self):
                return rows

            def scalars(self):
                return self

        return _Res()

    async def get(self, model, pk):
        return self._get_values.get((model, pk))

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        self.flushed += 1

    async def commit(self):
        return None


def _fake_session_maker(session):
    @asynccontextmanager
    async def _cm():
        @asynccontextmanager
        async def _begin():
            yield

        session.begin = _begin
        yield session

    return _cm


def _fake_user(user_id: int = 7, username: str = "owner"):
    return SimpleNamespace(id=user_id, username=username, email=f"{username}@example.invalid", is_active=True)


# ---------------------------------------------------------------------------
# Pure domain logic: capability, idempotency, imprecise dates, quiet hours, states
# ---------------------------------------------------------------------------


def test_commitment_capability_registered_and_labeled():
    assert COMMITMENT_CAPABILITY in CAPABILITY_REGISTRY
    assert COMMITMENT_CAPABILITY in UNSUPPORTED_CAPABILITY_REASONS
    assert COMMITMENT_CAPABILITY in CAPABILITY_LABELS_RU
    spec = CAPABILITY_REGISTRY[COMMITMENT_CAPABILITY]
    assert spec.approval_policy == "per_item"


def test_idempotency_key_and_citation_ref_are_deterministic():
    assert commitment_idempotency_key("message", 42) == "commitment:message:42"
    assert commitment_citation_ref("message", 42, thread_id=9) == "communication_thread:9:message:42"
    assert commitment_citation_ref("document", 11) == "document:11"
    assert commitment_citation_ref("followup_snippet", 5) == "followup_snippet:5"


@pytest.mark.parametrize(
    "phrase",
    [
        "в начале следующей недели",
        "до конца месяца",
        "на следующей неделе",
        "скоро",
        "в ближайшее время",
        "потом",
    ],
)
def test_parse_explicit_due_blocks_imprecise_phrases(phrase):
    due_at, due_date, requires_confirmation = parse_explicit_due(phrase, timezone_name="Europe/Moscow")
    assert due_at is None
    assert due_date is None
    assert requires_confirmation is True


def test_parse_explicit_due_resolves_date_and_aware_datetime():
    due_at, due_date, requires_confirmation = parse_explicit_due("2026-05-14", timezone_name="Europe/Moscow")
    assert due_at is None
    assert due_date == date(2026, 5, 14)
    assert requires_confirmation is False

    due_at2, due_date2, requires_confirmation2 = parse_explicit_due("2026-05-14 15:30", timezone_name="Europe/Moscow")
    assert due_date2 is None
    assert requires_confirmation2 is False
    assert due_at2 == datetime(2026, 5, 14, 12, 30, tzinfo=UTC)


def test_parse_explicit_due_rejects_ambiguous_or_naive_due_at():
    with pytest.raises(Exception):
        parse_explicit_due(
            due_at=datetime(2026, 5, 14, 12, 0, tzinfo=UTC),
            due_date=date(2026, 5, 14),
        )
    with pytest.raises(Exception):
        parse_explicit_due(due_at=datetime(2026, 5, 14, 12, 0))


def test_quiet_hours_reschedules_evening_and_overnight_without_dropping():
    tz = "Europe/Moscow"
    # 22:30 MSK -> 08:00 MSK next morning
    evening_utc = datetime(2026, 5, 14, 22, 30, tzinfo=ZoneInfo(tz)).astimezone(UTC)
    sched = compute_commitment_reminder_schedule(evening_utc, None, timezone_name=tz)
    assert sched["rescheduled_for_quiet_hours"] is True
    assert sched["scheduled_utc"].astimezone(ZoneInfo(tz)) == datetime(2026, 5, 15, 8, 0, tzinfo=ZoneInfo(tz))
    # Escalation (+24h from 08:00 next morning) lands at 08:00 the following morning (outside quiet hours)
    assert sched["escalation_scheduled_utc"].astimezone(ZoneInfo(tz)) == datetime(
        2026, 5, 16, 8, 0, tzinfo=ZoneInfo(tz)
    )
    assert sched["escalation_rescheduled_for_quiet_hours"] is False

    # 02:15 MSK -> 08:00 MSK same day
    night_utc = datetime(2026, 5, 15, 2, 15, tzinfo=ZoneInfo(tz)).astimezone(UTC)
    sched_night = compute_commitment_reminder_schedule(night_utc, None, timezone_name=tz)
    assert sched_night["rescheduled_for_quiet_hours"] is True
    assert sched_night["scheduled_utc"].astimezone(ZoneInfo(tz)) == datetime(2026, 5, 15, 8, 0, tzinfo=ZoneInfo(tz))

    # Daytime 14:00 MSK stays at 14:00 MSK
    day_utc = datetime(2026, 5, 15, 14, 0, tzinfo=ZoneInfo(tz)).astimezone(UTC)
    sched_day = compute_commitment_reminder_schedule(day_utc, None, timezone_name=tz)
    assert sched_day["rescheduled_for_quiet_hours"] is False
    assert sched_day["scheduled_utc"].astimezone(ZoneInfo(tz)) == datetime(2026, 5, 15, 14, 0, tzinfo=ZoneInfo(tz))


def test_build_commitment_proposal_clears_due_on_imprecise_date_and_stores_no_body():
    proposal = build_commitment_proposal(
        source_kind="message",
        source_id=101,
        commitment_text="Прислать договор в начале следующей недели",
        counterparty="Иван Петров",
        contact_id=55,
        channel="email",
        thread_id=12,
        proposed_due_text="в начале следующей недели",
        timezone_name="Europe/Moscow",
    )
    assert proposal["requires_confirmation"] is True
    assert proposal["due_at"] is None
    assert proposal["due_date"] is None
    assert proposal["state"] == STATUS_REQUIRES_CONFIRMATION
    assert proposal["state_label"] == STATUS_LABELS[STATUS_REQUIRES_CONFIRMATION]
    assert proposal["citation_ref"] == "communication_thread:12:message:101"
    assert "body" not in proposal


def test_commitment_state_mapping_covers_full_lifecycle():
    assert commitment_state_from_records(requires_confirmation=True)[0] == STATUS_REQUIRES_CONFIRMATION
    assert commitment_state_from_records(command_state="draft", requires_confirmation=False)[0] == STATUS_PENDING
    assert commitment_state_from_records(command_state="cancelled")[0] == STATUS_DISMISSED
    assert commitment_state_from_records(task_status="done", command_state="succeeded")[0] == STATUS_COMPLETED
    assert (
        commitment_state_from_records(
            task_status="todo",
            command_state="succeeded",
            outcome_summary={"commitment_state": STATUS_SNOOZED},
        )[0]
        == STATUS_SNOOZED
    )
    assert commitment_state_from_records(task_status="todo", command_state="succeeded")[0] == STATUS_CONFIRMED


def test_triage_followup_proposal_marks_imprecise_subject_and_attaches_commitment_metadata():
    proposals = build_thread_proposals(
        thread_id=88,
        category=TRIAGE_NEEDS_REPLY,
        subject="Пришлём смету в начале следующей недели",
        channel="email",
        contact_display_name="ООО Ромашка",
        contact_id=17,
        inbound_message_id=404,
        last_message_at=datetime(2026, 5, 14, 12, 0, tzinfo=UTC),
        reason="Упомянута договорённость",
    )
    fup = next(p for p in proposals if p.kind == PROPOSAL_FOLLOWUP)
    assert fup.fields["source_kind"] == "message"
    assert fup.fields["source_id"] == 404
    assert fup.fields["thread_id"] == 88
    assert fup.fields["contact_id"] == 17
    assert fup.fields["citation_ref"] == "communication_thread:88:message:404"
    assert fup.fields["requires_confirmation"] is True
    assert fup.fields["proposed_due_date"] is None
    assert fup.fields["due_at"] == ""


# ---------------------------------------------------------------------------
# Notification reminders: quiet hours default, commitment rights, honest gaps
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reminders_allowed_at_enforces_default_quiet_hours_when_preference_absent():
    msk_late = datetime(2026, 5, 14, 22, 15, tzinfo=ZoneInfo("Europe/Moscow")).astimezone(UTC)
    svc = reminders_mod.reminder_notifications
    # Without default_quiet_hours (legacy planner tasks), None preference means no quiet hours
    next_at_legacy, reason_legacy = await svc.allowed_at(
        _FakeSession(scalar_values=[None]), 7, "Europe/Moscow", msk_late, default_quiet_hours=False
    )
    assert next_at_legacy is None
    assert reason_legacy is None
    # With default_quiet_hours=True (commitments), None preference enforces 21:00-08:00
    next_at_comm, reason_comm = await svc.allowed_at(
        _FakeSession(scalar_values=[None]), 7, "Europe/Moscow", msk_late, default_quiet_hours=True
    )
    assert reason_comm == "quiet_hours"
    assert next_at_comm.astimezone(ZoneInfo("Europe/Moscow")) == datetime(
        2026, 5, 15, 8, 0, tzinfo=ZoneInfo("Europe/Moscow")
    )


@pytest.mark.asyncio
async def test_personal_inbox_routes_commitment_reminder_to_canonical_task(monkeypatch):
    event = SimpleNamespace(tenant_id=1, related_entity_type=COMMITMENT_NOTIFICATION_TYPE, related_entity_id=321)
    inbox = PersonalInbox(_fake_user())
    inbox._memberships = [SimpleNamespace(tenant_id=1, role_id=1)]
    inbox._grants[1] = workspace_grants("owner")
    monkeypatch.setattr(
        reminders_mod.reminder_notifications,
        "commitment_destination",
        AsyncMock(return_value="/tasks/321"),
    )
    assert await inbox.destination(event) == "/tasks/321"


@pytest.mark.asyncio
async def test_dispatch_pending_reports_honest_gap_for_unavailable_email_channel(monkeypatch):
    from app.models.notifications import NotificationDelivery

    now = datetime(2026, 5, 15, 10, 0, tzinfo=UTC)
    delivery = SimpleNamespace(
        id=9,
        tenant_id=1,
        notification_id=77,
        user_id=7,
        channel="email",
        state="pending",
        next_attempt_at=now - timedelta(minutes=5),
        started_at=None,
        sent_at=None,
        error_code=None,
    )

    session = _FakeSession(
        execute_rows=[[9]],
        get_values={(NotificationDelivery, 9): delivery},
        scalar_values=[delivery, None],
    )
    monkeypatch.setattr(reminders_mod, "async_session_maker", _fake_session_maker(session))
    monkeypatch.setattr(
        reminders_mod.reminder_notifications,
        "_rights",
        AsyncMock(return_value=SimpleNamespace(timezone="Europe/Moscow", default_quiet_hours=True)),
    )

    with tenant_scope(1):
        counts = await reminders_mod.reminder_notifications.dispatch_pending(now=now)
    assert counts["blocked"] == 1
    assert delivery.state == "blocked"
    assert delivery.error_code == "email_channel_unavailable"


# ---------------------------------------------------------------------------
# CommitmentService async workflows (mocked DB)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approve_proposal_refuses_imprecise_date_and_dismissed_commitment(monkeypatch):
    svc = CommitmentService()
    user = _fake_user()
    monkeypatch.setattr(
        "app.services.communications.commitments.task_service.action_actor",
        AsyncMock(return_value=(1, 7, True)),
    )

    # 1. Imprecise date blocked before creating anything
    monkeypatch.setattr(
        svc,
        "_load_source_for_proposal",
        AsyncMock(
            return_value={
                "source_kind": "message",
                "source_id": 50,
                "thread_id": 10,
                "connection_id": 3,
                "original_id": "msg-50",
                "channel": "email",
                "counterparty": "Анна",
                "contact_id": 14,
                "subject": "Договор в начале следующей недели",
                "boundary": "cloud",
            }
        ),
    )
    monkeypatch.setattr(svc, "_find_command", AsyncMock(return_value=None))

    session = _FakeSession()
    with tenant_scope(1), permission_scope(user, member_grants=workspace_grants("owner")):
        with pytest.raises(CommitmentDateConfirmationRequired):
            await svc.approve_proposal(
                session,
                source_kind="message",
                source_id=50,
                thread_id=10,
                due_text="в начале следующей недели",
            )
    assert session.added == []

    # 2. Dismissed commitment cannot be resurrected by approve_proposal
    dismissed_cmd = SimpleNamespace(
        id=99,
        state="cancelled",
        outcome_summary={"decision": "dismissed", "commitment_state": STATUS_DISMISSED},
    )
    monkeypatch.setattr(svc, "_find_command", AsyncMock(return_value=dismissed_cmd))
    with tenant_scope(1), permission_scope(user, member_grants=workspace_grants("owner")):
        with pytest.raises(CommitmentDismissedError):
            await svc.approve_proposal(
                session,
                source_kind="message",
                source_id=50,
                thread_id=10,
                due_date=date(2026, 5, 20),
            )


@pytest.mark.asyncio
async def test_approve_proposal_idempotent_replay_returns_existing_task_and_reminder(monkeypatch):
    svc = CommitmentService()
    user = _fake_user()
    monkeypatch.setattr(
        "app.services.communications.commitments.task_service.action_actor",
        AsyncMock(return_value=(1, 7, True)),
    )
    existing_cmd = SimpleNamespace(
        id=88,
        state="succeeded",
        outcome_summary={
            "decision": "accepted",
            "commitment_state": STATUS_CONFIRMED,
            "task_id": 501,
            "notification_id": 701,
            "delivery_id": 801,
            "reminder_channel": "telegram",
            "delivery_state": "pending",
            "error_code": None,
        },
        payload={"citation_ref": "communication_thread:10:message:50", "counterparty": "Анна"},
    )
    existing_task = SimpleNamespace(id=501, tenant_id=1, status="todo", deleted_at=None)
    monkeypatch.setattr(
        "app.services.communications.commitments.task_service.project_for_actor",
        AsyncMock(return_value=[SimpleNamespace(id=501, status="todo")]),
    )
    monkeypatch.setattr(svc, "_find_command", AsyncMock(return_value=existing_cmd))
    monkeypatch.setattr(
        svc,
        "_load_source_for_proposal",
        AsyncMock(
            return_value={
                "source_kind": "message",
                "source_id": 50,
                "thread_id": 10,
                "connection_id": 3,
                "original_id": "msg-50",
                "channel": "email",
                "counterparty": "Анна",
                "contact_id": 14,
                "subject": "Подписать акт",
                "boundary": "cloud",
            }
        ),
    )
    session = _FakeSession(scalar_values=[existing_task])
    with tenant_scope(1), permission_scope(user, member_grants=workspace_grants("owner")):
        result = await svc.approve_proposal(
            session,
            source_kind="message",
            source_id=50,
            thread_id=10,
            due_date=date(2026, 5, 20),
        )
    assert result["idempotent_replay"] is True
    assert result["created"] is False
    assert result["task_id"] == 501
    assert result["reminder"]["notification_id"] == 701
    assert session.added == []


@pytest.mark.asyncio
async def test_propose_from_source_never_resurrects_dismissed_commitment(monkeypatch):
    svc = CommitmentService()
    user = _fake_user()
    monkeypatch.setattr(
        "app.services.communications.commitments.task_service.action_actor",
        AsyncMock(return_value=(1, 7, True)),
    )
    dismissed_cmd = SimpleNamespace(
        id=99,
        state="cancelled",
        outcome_summary={"decision": "dismissed", "commitment_state": STATUS_DISMISSED},
        payload={"citation_ref": "communication_thread:10:message:50"},
    )
    monkeypatch.setattr(
        svc,
        "_load_source_for_proposal",
        AsyncMock(
            return_value={
                "source_kind": "message",
                "source_id": 50,
                "thread_id": 10,
                "connection_id": 3,
                "original_id": "msg-50",
                "channel": "email",
                "counterparty": "Анна",
                "contact_id": 14,
                "subject": "Подписать акт",
                "boundary": "cloud",
            }
        ),
    )
    monkeypatch.setattr(svc, "_find_command", AsyncMock(return_value=dismissed_cmd))
    session = _FakeSession()
    with tenant_scope(1), permission_scope(user, member_grants=workspace_grants("owner")):
        res = await svc.propose_from_source(
            session,
            source_kind="message",
            source_id=50,
            thread_id=10,
            proposed_due_text="2026-05-20",
        )
    assert res["state"] == STATUS_DISMISSED
    assert res["resurrected"] is False
    assert res["task_id"] is None
    assert session.added == []


@pytest.mark.asyncio
async def test_open_reply_draft_uses_outbox_approval_without_auto_send(monkeypatch):
    svc = CommitmentService()
    user = _fake_user()
    monkeypatch.setattr(
        "app.services.communications.commitments.task_service.action_actor",
        AsyncMock(return_value=(1, 7, True)),
    )
    monkeypatch.setattr(
        svc,
        "resolve_citation",
        AsyncMock(
            return_value={
                "is_commitment": True,
                "citation_status": "available",
                "thread_id": 10,
                "inbound_message_id": 50,
            }
        ),
    )
    mock_materialize = AsyncMock(
        return_value={
            "draft": {"id": 900, "thread_id": 10, "state": "validated"},
            "requires_outbox_approval": True,
            "sent": False,
            "dispatched": False,
            "scheduled": False,
        }
    )
    monkeypatch.setattr("app.services.communications.commitments.materialize_triage_reply_draft", mock_materialize)

    with tenant_scope(1), permission_scope(user, member_grants=workspace_grants("owner")):
        out = await svc.open_reply_draft(
            _FakeSession(),
            task_id=501,
            body="Отправим документы сегодня к 17:00.",
            subject="Re: Договор",
            timezone_name="Europe/Moscow",
        )
    assert out["sent"] is False
    assert out["requires_outbox_approval"] is True
    kwargs = mock_materialize.await_args.kwargs
    assert kwargs["thread_id"] == 10
    assert kwargs["inbound_message_id"] == 50
    assert kwargs["auto_send"] is False
    assert kwargs["bypass_approval"] is False


@pytest.mark.asyncio
async def test_open_reply_draft_refuses_when_permission_denied_or_source_missing(monkeypatch):
    svc = CommitmentService()
    monkeypatch.setattr(
        "app.services.communications.commitments.task_service.action_actor",
        AsyncMock(return_value=(1, 7, True)),
    )
    monkeypatch.setattr(
        svc,
        "resolve_citation",
        AsyncMock(return_value={"is_commitment": True, "citation_status": "permission_denied"}),
    )
    with pytest.raises(CommitmentPermissionDenied):
        await svc.open_reply_draft(_FakeSession(), task_id=501, body="Привет")

    monkeypatch.setattr(
        svc,
        "resolve_citation",
        AsyncMock(return_value={"is_commitment": True, "citation_status": "source_unavailable"}),
    )
    with pytest.raises(CommitmentSourceUnavailable):
        await svc.open_reply_draft(_FakeSession(), task_id=501, body="Привет")


# ---------------------------------------------------------------------------
# Calendar non-duplication & commitment vs event distinction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_calendar_view_distinguishes_commitment_deadline_from_synced_event(monkeypatch):
    user = _fake_user()
    event_row = {
        "title": "Созвон с клиентом",
        "when": datetime(2026, 5, 15, 12, 0, tzinfo=UTC),
    }

    monkeypatch.setattr(task_surface_svc, "async_session_maker", _fake_session_maker(_FakeSession()))
    monkeypatch.setattr(
        task_surface_svc.planner_service,
        "calendar_range",
        AsyncMock(return_value={"items": [], "next_before_id": None}),
    )
    monkeypatch.setattr(task_surface_svc, "_mapped_task_ids", AsyncMock(return_value={}))
    monkeypatch.setattr(
        task_surface_svc,
        "actor_identity",
        AsyncMock(return_value=(1, 7, True)),
    )
    monkeypatch.setattr(
        "app.services.workspace.task_queries.canonical_deadlines_in_range",
        AsyncMock(
            return_value=[
                {
                    "task_id": 601,
                    "title": "Отправить КП клиенту",
                    "when": datetime(2026, 5, 15, 11, 0, tzinfo=UTC),
                    "is_commitment": True,
                }
            ]
        ),
    )
    monkeypatch.setattr(
        "app.services.workspace.task_queries.scheduled_in_range",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        task_surface_svc.calendar_service,
        "events_range",
        AsyncMock(
            return_value={
                "state": "available",
                "items": [event_row],
                "complete": True,
            }
        ),
    )
    monkeypatch.setattr(
        task_surface_svc,
        "_agent_page",
        AsyncMock(return_value={"items": [], "range_complete": True, "next_agent_at": None, "next_agent_id": None}),
    )

    with tenant_scope(1), permission_scope(user, member_grants=workspace_grants("owner")):
        data = await task_surface_svc.calendar_view(timezone_name="Europe/Moscow", year=2026, month=5)

    providers = {p["kind"]: p for p in data["providers"]}
    planner_items = providers["planner"]["items"]
    event_items = providers["event"]["items"]

    assert len(planner_items) == 1
    assert planner_items[0]["kind"] == "commitment_deadline"
    assert planner_items[0]["kind_label"] == "Договорённость"
    assert planner_items[0]["canonical_task_id"] == 601
    assert planner_items[0]["date"] == "2026-05-15"
    assert planner_items[0]["time"] == "14:00"  # 11:00 UTC in Europe/Moscow (+3)

    assert len(event_items) == 1
    assert event_items[0]["kind"] == "event"
    assert event_items[0]["kind_label"] == "Событие"


# ---------------------------------------------------------------------------
# Web routes: approve, reject, task list filters, commitment reply draft
# ---------------------------------------------------------------------------


def _build_web_app():
    app = FastAPI()

    @app.middleware("http")
    async def _inject_state(request, call_next):
        request.state.tenant_id = 1
        request.state.tenant = SimpleNamespace(id=1, timezone="Europe/Moscow")
        request.state.web_user = _fake_user()
        request.state.web_perms = workspace_grants("owner")
        return await call_next(request)

    app.include_router(web_communications.router, prefix="/web")
    app.include_router(web_task_surface.router, prefix="/web")
    return app


def test_web_commitment_approve_and_reject_routes(monkeypatch):
    app = _build_web_app()
    client = TestClient(app)

    monkeypatch.setattr(web_communications, "ensure_csrf", lambda _req, tok: tok == "good-csrf")
    monkeypatch.setattr(web_communications, "perms_can", lambda _req, _res, _act: True)
    monkeypatch.setattr(web_communications, "async_session_maker", _fake_session_maker(_FakeSession()))

    approve_mock = AsyncMock(return_value={"task_id": 812, "reused": False, "state": STATUS_CONFIRMED})
    reject_mock = AsyncMock(return_value={"command_id": 91, "state": STATUS_DISMISSED, "dismissed": True})
    monkeypatch.setattr(web_communications.commitment_service, "approve_proposal", approve_mock)
    monkeypatch.setattr(web_communications.commitment_service, "reject_proposal", reject_mock)

    # Bad CSRF -> 403
    bad = client.post(
        "/web/communications/threads/12/commitments/approve",
        data={"_csrf": "bad", "source_id": "50", "due_date": "2026-05-20"},
    )
    assert bad.status_code == 403

    # Good approve -> 303 redirect to canonical task card /web/tasks/812
    ok = client.post(
        "/web/communications/threads/12/commitments/approve",
        data={
            "_csrf": "good-csrf",
            "source_id": "50",
            "title": "Выслать счёт",
            "due_date": "2026-05-20",
            "reminder_channel": "telegram",
        },
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert ok.headers["location"] == "/web/tasks/812"
    assert approve_mock.await_args.kwargs["due_text"] == "2026-05-20"
    assert approve_mock.await_args.kwargs["timezone_name"] == "Europe/Moscow"

    # Imprecise date -> 422
    monkeypatch.setattr(
        web_communications.commitment_service,
        "approve_proposal",
        AsyncMock(side_effect=CommitmentDateConfirmationRequired("explicit_due_date_required")),
    )
    imprecise = client.post(
        "/web/communications/threads/12/commitments/approve",
        data={"_csrf": "good-csrf", "source_id": "50", "due_text": "в начале следующей недели"},
    )
    assert imprecise.status_code == 422
    assert imprecise.json()["error"] == "date_confirmation_required"

    # Reject -> 303 redirect back to inbox
    rej = client.post(
        "/web/communications/threads/12/commitments/reject",
        data={"_csrf": "good-csrf", "source_id": "50", "reason": "Не актуально"},
        follow_redirects=False,
    )
    assert rej.status_code == 303
    assert rej.headers["location"] == "/web/communications?tab=inbox&thread_id=12"


def test_web_task_hub_passes_intersecting_commitments_and_today_filters(monkeypatch):
    app = _build_web_app()
    client = TestClient(app)
    user = _fake_user()

    task_list_mock = AsyncMock(
        return_value={
            "scope": "mine",
            "can_team": True,
            "status_filter": "open",
            "priority_filter": "",
            "filters": ["commitments", "today"],
            "items": [],
            "next_before_id": None,
        }
    )
    monkeypatch.setattr("app.services.workspace.task_hub.task_list", task_list_mock)
    monkeypatch.setattr("app.services.workspace.task_hub.pending_decisions", AsyncMock(return_value=[]))
    monkeypatch.setattr(web_task_surface, "_can_assist", AsyncMock(return_value=False))
    monkeypatch.setattr(web_task_surface, "render", lambda _req, _tpl, **ctx: ctx)

    with tenant_scope(1), permission_scope(user, member_grants=workspace_grants("owner")):
        resp = client.get("/web/tasks?filter=commitments&filter=today")

    assert resp.status_code == 200
    kwargs = task_list_mock.await_args.kwargs
    assert kwargs["filters"] == ["commitments", "today"]
    assert kwargs["timezone_name"] == "Europe/Moscow"


def test_web_commitment_reply_draft_route_redirects_to_outbox(monkeypatch):
    app = _build_web_app()
    client = TestClient(app)
    user = _fake_user()

    monkeypatch.setattr(web_task_surface, "ensure_csrf", lambda _req, tok: tok == "good-csrf")
    monkeypatch.setattr("app.core.database.async_session_maker", _fake_session_maker(_FakeSession()))
    reply_mock = AsyncMock(
        return_value={
            "draft": {"id": 99, "thread_id": 12, "state": "validated"},
            "requires_outbox_approval": True,
            "sent": False,
        }
    )
    monkeypatch.setattr("app.services.communications.commitments.commitment_service.open_reply_draft", reply_mock)

    with tenant_scope(1), permission_scope(user, member_grants=workspace_grants("owner")):
        resp = client.post(
            "/web/tasks/812/commitment/reply-draft",
            data={"_csrf": "good-csrf", "subject": "Re: Счёт", "body": "Направим сегодня."},
            follow_redirects=False,
        )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/web/communications?tab=outbox&thread_id=12"


# ---------------------------------------------------------------------------
# Jinja StrictUndefined template rendering checks
# ---------------------------------------------------------------------------


def _strict_env():
    env = app_templates.env.overlay(undefined=jinja2.StrictUndefined)
    return env


def test_inbox_triage_template_renders_commitment_proposal_strict():
    env = _strict_env()
    html = env.get_template("web/_inbox_triage.html").render(
        csrf="tok-1",
        selected_thread_triage={
            "thread_id": 12,
            "category": "needs_reply",
            "category_label": "Нужен ответ",
            "basis": "правила",
            "is_model_fact": False,
            "assignee": None,
            "reason": "Найдена договорённость",
            "model_notice": None,
            "proposals": [
                {
                    "kind": "followup",
                    "label": "Договорённость в задачу",
                    "title": "Договорённость с Иван: Выслать договор",
                    "summary": "Неточная формулировка срока — подтвердите конкретную дату перед созданием задачи.",
                    "target_route": "/web/communications?tab=inbox&thread_id=12",
                    "fields": {
                        "source_id": 50,
                        "counterparty": "Иван",
                        "channel_label": "Email",
                        "citation_ref": "communication_thread:12:message:50",
                        "requires_confirmation": True,
                        "proposed_due_date": None,
                        "commitment_text": "Выслать договор",
                    },
                }
            ],
        },
    )
    assert "data-commitment-approve-form" in html
    assert "data-commitment-date-warning" in html
    assert "Создать задачу" in html
    assert "Отклонить" in html
    assert "/web/communications/threads/12/commitments/approve" in html


def test_task_item_card_and_detail_templates_render_commitment_states_strict():
    env = _strict_env()
    item = {
        "id": 812,
        "title": "Отправить КП",
        "status": "todo",
        "status_label": "Ожидает",
        "priority": "medium",
        "priority_label": "Обычный",
        "visibility": "private",
        "visibility_label": "Личная",
        "active_run": None,
        "latest_run": None,
        "next_run_at": None,
        "description": "По переписке",
        "version": 1,
        "is_commitment": True,
        "due_at": None,
        "due_date": "2026-05-20",
        "href": "/web/tasks/812",
        "delegable": False,
        "editable": False,
        "quick_actions": [],
    }
    card_html = env.get_template("web/_task_item_card.html").render(item=item, csrf="tok-1", _tz="Europe/Moscow")
    assert "data-task-commitment-badge" in card_html
    assert "Договорённость" in card_html

    from tests.unit_web.test_p22_t08_task_hub import _tab_context, _task, _templates

    detail_env = _templates()

    def _render_detail(commitment_payload):
        context = _tab_context()
        context.update(
            digest_link=None,
            task={
                **_task(812).model_dump(),
                "title": "Отправить КП",
                "status_label": "Ожидает",
                "visibility_label": "Личная",
                "href": "/tasks/812",
                "extended_href": None,
                "trigger": None,
                "participants": [],
                "is_commitment": True,
                "commitment": commitment_payload,
            },
            actions={
                "version": 1,
                "actions": [],
                "pending_decisions": [],
            },
            receipts=[],
            can_manage=True,
            due_input="2026-05-20",
        )
        return detail_env.get_template("web/task_hub_detail.html").render(**context)

    # 1. Available citation + reply form
    avail_html = _render_detail(
        {
            "is_commitment": True,
            "state": STATUS_CONFIRMED,
            "state_label": STATUS_LABELS[STATUS_CONFIRMED],
            "counterparty": "ООО Ромашка",
            "channel": "email",
            "channel_label": "Email",
            "citation_ref": "communication_thread:12:message:50",
            "citation_status": "available",
            "citation_href": "/web/communications?tab=inbox&thread_id=12",
            "can_reply": True,
            "reminder": {"channel": "telegram", "attempt_count": 1, "gap_reason": None},
        }
    )
    assert "data-commitment-citation-link" in avail_html
    assert "data-commitment-reply-form" in avail_html
    assert "data-commitment-snooze-form" in avail_html
    assert "ООО Ромашка" in avail_html

    # 2. Permission denied -> explicit refusal, no link, no reply form
    denied_html = _render_detail(
        {
            "is_commitment": True,
            "state": STATUS_CONFIRMED,
            "state_label": STATUS_LABELS[STATUS_CONFIRMED],
            "counterparty": None,
            "channel": "email",
            "channel_label": "Email",
            "citation_status": "permission_denied",
            "citation_href": None,
            "refusal_reason": "Нет прав на просмотр исходного сообщения.",
            "can_reply": False,
            "reminder": {"channel": "telegram", "attempt_count": 1, "gap_reason": None},
        }
    )
    assert "data-commitment-permission-refusal" in denied_html
    assert "data-commitment-citation-link" not in denied_html
    assert "data-commitment-reply-form" not in denied_html

    # 3. Deleted/revoked source + unavailable reminder channel gap
    unavail_html = _render_detail(
        {
            "is_commitment": True,
            "state": STATUS_CONFIRMED,
            "state_label": STATUS_LABELS[STATUS_CONFIRMED],
            "counterparty": "ООО Ромашка",
            "channel": "email",
            "channel_label": "Email",
            "citation_status": "source_unavailable",
            "citation_href": None,
            "unavailable_reason": "Исходное сообщение удалено или канал отключён.",
            "can_reply": False,
            "reminder": {
                "channel": "email",
                "attempt_count": 1,
                "gap_reason": "email_channel_unavailable",
            },
        }
    )
    assert "data-commitment-unavailable" in unavail_html
    assert "data-commitment-reminder-gap" in unavail_html
    assert "email_channel_unavailable" in unavail_html


def test_task_hub_template_renders_intersecting_commitment_and_today_filters_strict():
    from tests.unit_web.test_p22_t08_task_hub import _tab_context, _templates

    env = _templates()
    context = _tab_context()
    context.update(
        page={
            "scope": "mine",
            "can_team": True,
            "status_filter": "open",
            "priority_filter": "",
            "filters": ["commitments", "today"],
            "items": [
                {
                    "id": 901,
                    "title": "Выслать договор",
                    "status": "todo",
                    "status_label": "Ожидает",
                    "priority": "medium",
                    "priority_label": "Обычный",
                    "visibility": "private",
                    "visibility_label": "Личная",
                    "active_run": None,
                    "latest_run": None,
                    "next_run_at": None,
                    "is_commitment": True,
                    "due_at": None,
                    "due_date": "2026-05-20",
                    "href": "/web/tasks/901",
                    "delegable": False,
                    "editable": False,
                    "quick_actions": [],
                }
            ],
            "next_before_id": 42,
        },
        active_filters=["commitments", "today"],
        decisions={"total": 0, "items": []},
        can_create=True,
        can_assist=False,
        run_key="rk-1",
    )
    html = env.get_template("web/task_hub.html").render(**context)
    assert 'data-task-filter="commitments"' in html
    assert 'data-task-filter="today"' in html
    assert "Договорённости" in html
    assert "Сегодня" in html
    assert "filter=commitments" in html
    assert 'href="/knowledge/followups?boundary=cloud"' in html
    assert "filter=today" in html
    assert "before_id=42" in html
    assert "scope=team&status=open&filter=commitments&boundary=cloud&filter=today" in html.replace("&amp;", "&")


def test_is_connection_revoked_inspects_workspace_connection_state():
    from app.services.communications.triage import _is_connection_revoked

    assert _is_connection_revoked(SimpleNamespace(is_active=True, state="verified")) is False
    assert _is_connection_revoked(SimpleNamespace(is_active=True, state="unverified")) is False
    assert _is_connection_revoked(SimpleNamespace(is_active=True, state="reauth")) is True
    assert _is_connection_revoked(SimpleNamespace(is_active=True, state="error")) is True
    assert _is_connection_revoked(SimpleNamespace(is_active=True, state="disabled")) is True
    assert _is_connection_revoked(SimpleNamespace(is_active=False, state="verified")) is True


@pytest.mark.asyncio
async def test_planner_reminders_job_runs_commitment_escalations_before_dispatch(monkeypatch):
    from app.jobs.job_handlers import planner_reminders

    call_order: list[str] = []

    async def _due(*, limit):
        call_order.append(f"due:{limit}")
        return {"sent": 0}

    async def _esc(*, limit):
        call_order.append(f"escalate:{limit}")
        return {"scheduled": 1, "already_escalated": 0}

    async def _disp(*, limit):
        call_order.append(f"dispatch:{limit}")
        return {"sent": 1, "blocked": 0, "unknown": 0, "deferred": 0}

    monkeypatch.setattr(planner_reminders.reminder_service, "dispatch_due", _due)
    monkeypatch.setattr(planner_reminders, "escalate_commitments", _esc)
    monkeypatch.setattr(planner_reminders.reminder_notifications, "dispatch_pending", _disp)

    out = await planner_reminders.handle_planner_reminders({"limit": 15})
    assert call_order == ["due:15", "escalate:15", "dispatch:15"]
    assert out["escalations"] == {"scheduled": 1, "already_escalated": 0}


def test_web_commitment_snooze_route_and_template(monkeypatch):
    app = _build_web_app()
    client = TestClient(app)
    user = _fake_user()

    monkeypatch.setattr(web_task_surface, "ensure_csrf", lambda _req, tok: tok == "good-csrf")
    monkeypatch.setattr("app.core.database.async_session_maker", _fake_session_maker(_FakeSession()))
    snooze_mock = AsyncMock(
        return_value={
            "task": SimpleNamespace(id=812, version=2),
            "state": STATUS_SNOOZED,
            "state_label": STATUS_LABELS[STATUS_SNOOZED],
            "reminder": {"notification_id": 901, "delivery_id": 902, "delivery_state": "pending"},
        }
    )
    monkeypatch.setattr("app.services.communications.commitments.commitment_service.snooze_commitment", snooze_mock)

    with tenant_scope(1), permission_scope(user, member_grants=workspace_grants("owner")):
        # Bad CSRF -> 403
        bad = client.post(
            "/web/tasks/812/commitment/snooze",
            data={"_csrf": "bad", "expected_version": "1", "snooze_until_date": "2026-06-10"},
        )
        assert bad.status_code == 403

        # Imprecise phrasing refused -> 422
        imp = client.post(
            "/web/tasks/812/commitment/snooze",
            data={"_csrf": "good-csrf", "expected_version": "1", "snooze_until_date": "до конца месяца"},
        )
        assert imp.status_code == 422
        assert imp.json()["error"] == "date_confirmation_required"

        # Valid date -> 303 redirect to task card
        ok = client.post(
            "/web/tasks/812/commitment/snooze",
            data={"_csrf": "good-csrf", "expected_version": "1", "snooze_until_date": "2026-06-10"},
            follow_redirects=False,
        )
        assert ok.status_code == 303
        assert ok.headers["location"] == "/web/tasks/812"
        assert snooze_mock.await_args.kwargs["expected_version"] == 1
        assert snooze_mock.await_args.kwargs["snooze_until_date"] == date(2026, 6, 10)
        assert snooze_mock.await_args.kwargs["timezone_name"] == "Europe/Moscow"

        # JSON receipt with preset
        preset_resp = client.post(
            "/web/tasks/812/commitment/snooze",
            data={"_csrf": "good-csrf", "expected_version": "2", "snooze_preset": "+3d"},
            headers={"Accept": "application/json"},
        )
        assert preset_resp.status_code == 200
        assert preset_resp.json()["state"] == STATUS_SNOOZED
