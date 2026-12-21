"""Read-only status projects allowed timings and evidence, not send rights."""

__source_only__ = True

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, select_autoescape

from app.services.digest.delivery_status import outcome, timing
from app.services.social.brief_delivery_status import InboxDeliveryStatus, _timing
from app.services.social.brief_schedule import MorningBriefSchedule
from app.web.deps import human_choice_label

UTC = timezone.utc
DUE = datetime(2026, 12, 14, 6, tzinfo=UTC)
TEMPLATES = Path(__file__).resolve().parents[2] / "app/web/templates"


def _subscription(**overrides):
    return SimpleNamespace(
        **(
            dict(
                id=11,
                creator_id=7,
                tenant_id=1,
                task_id=9,
                schedule_id=90,
                period="day",
                is_active=True,
                native_epoch=None,
                native_due_at=None,
                native_timezone=None,
                last_sent_at=DUE,
            )
            | overrides
        )
    )


def _alias(**overrides):
    return SimpleNamespace(
        **(
            dict(
                tenant_id=1,
                id=90,
                name="task-digest:9",
                job_type="digest.subscription",
                cron_expr="0 9 * * *",
                is_active=True,
                next_run_at=DUE,
            )
            | overrides
        )
    )


def test_digest_legacy_current_and_dormant_cursor_differ():
    assert timing(_subscription(), _alias(), owner=True, timezone_name="Europe/Kirov") == ("active", DUE, None)
    row = _subscription(native_epoch="synthetic", native_due_at=DUE, native_timezone="Europe/Kirov")
    alias = _alias(is_active=False, next_run_at=None)
    assert timing(row, alias, owner=True, timezone_name="Europe/Kirov") == ("staged", None, DUE)
    assert timing(row, alias, owner=False, timezone_name="Europe/Kirov") == ("staged", None, None)
    assert timing(row, _alias(), owner=True, timezone_name="Europe/Kirov") == ("unavailable", None, None)
    assert timing(_subscription(), _alias(tenant_id=2), owner=True, timezone_name="Europe/Kirov") == (
        "unavailable",
        None,
        None,
    )

    assert timing(_subscription(), _alias(), owner=True, timezone_name="UTC") == ("unavailable", None, None)
    assert timing(row, alias, owner=True, timezone_name="UTC") == ("unavailable", None, None)


def _proof(*, batch=None, admission=None, job=None, run=None):
    period = DUE.date()
    return (
        SimpleNamespace(
            **(
                dict(
                    id=17,
                    tenant_id=1,
                    subscription_id=11,
                    analysis_ids=[7],
                    status="sent",
                    run_id=3,
                    created_at=DUE,
                    period_start=period,
                    period_end=period,
                )
                | (batch or {})
            )
        ),
        SimpleNamespace(
            **(
                dict(
                    tenant_id=1,
                    subscription_id=11,
                    batch_id=17,
                    task_id=9,
                    creator_id=7,
                    schedule_id=90,
                    job_id=23,
                    epoch="owned-generation",
                    period="day",
                    timezone_name="Europe/Kirov",
                    due_at=DUE,
                )
                | (admission or {})
            )
        ),
        SimpleNamespace(
            **(
                dict(
                    id=23,
                    tenant_id=1,
                    job_type="digest.subscription",
                    agent_task_id=None,
                    initiated_by_user_id=None,
                    task_run_id=None,
                    status="done",
                    result={"status": "sent", "batch_id": 17},
                    finished_at=DUE + timedelta(minutes=3),
                )
                | (job or {})
            )
        ),
        SimpleNamespace(
            **(
                dict(
                    id=3,
                    tenant_id=1,
                    agent_task_id=None,
                    period="day",
                    period_start=period,
                    period_end=period,
                    status="sent",
                )
                | (run or {})
            )
        ),
    )


def _prepared(**kwargs):
    return _subscription(**(dict(native_epoch="owned-generation", native_timezone="Europe/Kirov") | kwargs))


@pytest.mark.parametrize(
    ("changes", "visible", "expected"),
    [
        ({}, {7}, ("sent", DUE + timedelta(minutes=3))),
        ({}, {8}, (None, None)),
        ({"run": {"status": "failed"}}, {7}, (None, None)),
        ({"batch": {"tenant_id": 2}}, {7}, (None, None)),
        ({"admission": {"job_id": 24}}, {7}, (None, None)),
        ({"admission": {"batch_id": 18}}, {7}, (None, None)),
        ({"job": {"result": {"status": "sent", "batch_id": 18}}}, {7}, (None, None)),
        ({"batch": {"status": "failed"}}, {7}, ("verify", DUE)),
    ],
)
def test_digest_latest_outcome_respects_analysis_and_exact_receipt_scope(changes, visible, expected):
    assert outcome(_prepared(), _proof(**changes), visible, viewer_id=7) == expected


def test_reassigned_current_creator_cannot_inherit_previous_actor_outcome():
    assert outcome(_prepared(creator_id=8), _proof(), {7}, viewer_id=8) == (None, None)
    assert outcome(_prepared(creator_id=8), _proof(), {7}, viewer_id=7) == (None, None)
    assert outcome(_prepared(), _proof(admission={"creator_id": 8}), {7}, viewer_id=7) == (None, None)


def test_legacy_delivery_and_pruned_native_job_are_unproven():
    batch, occurrence, job, run = _proof()
    assert outcome(_subscription(), (batch, None, job, run), {7}, viewer_id=7) == (None, None)
    assert outcome(_prepared(), (batch, occurrence, None, run), {7}, viewer_id=7) == (None, None)
    assert outcome(_prepared(), (batch, None, job, run), {7}, viewer_id=7) == (None, None)


def test_confirmed_empty_native_occurrence_uses_exact_job_completion():
    proof = _proof(
        batch={"status": "skipped", "analysis_ids": [], "run_id": None},
        job={"result": {"status": "skipped", "batch_id": 17}},
    )
    assert outcome(_prepared(), (*proof[:3], None), set(), viewer_id=7) == (
        "skipped",
        DUE + timedelta(minutes=3),
    )


def test_brief_status_uses_current_recipient_and_does_not_invent_schedule(monkeypatch):
    from app.services.social import brief_delivery_status as service

    monkeypatch.setattr(service, "schedule_for_task", lambda _: MorningBriefSchedule(1, 7, "09:00", "Europe/Kirov", 1))
    legacy = SimpleNamespace(tenant_id=1, is_active=True, next_run_at=DUE)
    assert _timing(1, 7, None, legacy) == ("active", DUE, None)
    assert _timing(1, 8, None, legacy) == ("unavailable", None, None)
    assert _timing(2, 7, None, legacy) == ("unavailable", None, None)

    native = SimpleNamespace(
        tenant_id=1,
        user_id=7,
        local_time="09:00",
        timezone_name="Europe/Kirov",
        days=1,
        enabled=True,
        inbox_consent=True,
        next_due_at=DUE,
    )
    assert _timing(1, 7, native, None) == ("staged", None, DUE)
    assert _timing(1, 7, native, legacy) == ("unavailable", None, None)
    assert _timing(1, 8, native, None) == ("unavailable", None, None)
    native.inbox_consent = False
    assert _timing(1, 7, native, None) == ("unavailable", None, None)


def _render(template, **context):
    env = Environment(
        loader=ChoiceLoader(
            [DictLoader({"web/base.html": "{% block content %}{% endblock %}"}), FileSystemLoader(TEMPLATES)]
        ),
        autoescape=select_autoescape(),
    )
    env.filters["ui_label"] = human_choice_label
    env.filters["human_dt"] = lambda value, **kwargs: value.isoformat()
    return BeautifulSoup(env.get_template("web/" + template + ".html").render(**context), "html.parser")


def test_rendered_status_does_not_promise_live_native_or_external_send():
    staged = dict(
        id=11, task_id=9, title="Personal", status="staged", active=True, can_edit=True, period="day", targets=[]
    )
    legacy = staged | dict(id=12, status="active", next_run=DUE)
    staged |= dict(saved_run=DUE, manual_unavailable=True)
    page = _render("digests", subscriptions=[staged, legacy], can_view=True, can_create=True)
    card = page.select_one("#subscription-11")
    assert "Автоотправка не запущена" in card.get_text()
    assert "не запланирована" in card.select_one("[data-digest-next]").get_text()
    assert "Сохранённый срок, без автоотправки" in card.get_text()
    assert card.select_one('form[action$="/send-now"] button').has_attr("disabled")
    assert "ручная отправка пока недоступна" in card.get_text()
    assert not page.select_one('#subscription-12 form[action$="/send-now"] button').has_attr("disabled")

    brief = SimpleNamespace(start=DUE.date(), end=DUE.date(), timezone="UTC", missing_providers=[])
    page = _render("social_brief", brief=brief, inbox_delivery=InboxDeliveryStatus("staged", saved_at=DUE, last_at=DUE))
    assert "автоотправка не запущена" in page.select_one("[data-brief-next]").get_text()
    assert "Во входящих" in page.select_one("[data-brief-outcome]").get_text()
    assert not _render("social_brief", brief=brief).select("[data-brief-outcome]")


def test_paused_configured_period_does_not_promise_next_dispatch():
    row = dict(
        id=13,
        task_id=9,
        title="Paused task",
        status="paused",
        active=False,
        period="month",
        schedule="1-го числа в 09:00",
        schedule_timezone="Europe/Kirov",
        targets=[],
    )
    page = _render("digests", subscriptions=[row], can_view=True, can_create=True)
    card = page.select_one("#subscription-13")
    assert "Выключена" in card.get_text()
    assert "Настроено: 1-го числа в 09:00" in card.get_text()
    assert "не запланирована" == card.select_one("[data-digest-next]").get_text()
    assert "Нет подтверждённых данных" == card.select_one("[data-digest-outcome]").get_text()
