"""Read-only status projects allowed timings and evidence, not send rights."""

__source_only__ = True

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, select_autoescape

from app.services.digest.delivery_status import outcome, timing
from app.services.social.brief_delivery_status import InboxDeliveryStatus, _timing
from app.services.social.brief_schedule import MorningBriefSchedule

UTC = timezone.utc
DUE = datetime(2026, 12, 14, 6, tzinfo=UTC)
TEMPLATES = Path(__file__).resolve().parents[2] / "app/web/templates"


def _subscription(**overrides):
    return SimpleNamespace(
        **(
            dict(
                id=11,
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


@pytest.mark.parametrize(
    ("batch_overrides", "run_status", "visible", "expected"),
    [
        ({}, "sent", {7}, ("sent", DUE)),
        ({}, None, {7}, (None, None)),
        ({}, "sent", {8}, (None, None)),
        ({"tenant_id": 2}, "sent", {7}, (None, None)),
        ({"status": "failed"}, "failed", {7}, ("verify", DUE)),
        ({"status": "skipped", "analysis_ids": [], "run_id": None}, None, set(), ("skipped", DUE)),
    ],
)
def test_digest_latest_outcome_respects_analysis_and_receipt_scope(batch_overrides, run_status, visible, expected):
    batch = SimpleNamespace(
        **(
            dict(tenant_id=1, subscription_id=11, analysis_ids=[7], status="sent", run_id=3, created_at=DUE)
            | batch_overrides
        )
    )
    assert outcome(_subscription(), (batch, run_status), visible) == expected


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
