"""Rendered digest subscription controls and delivery history."""

__source_only__ = True

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, select_autoescape

TEMPLATES = Path(__file__).resolve().parents[2] / "app/web/templates"


@pytest.fixture
def render():
    env = Environment(
        loader=ChoiceLoader(
            [
                DictLoader({"web/base.html": "{% block content %}{% endblock %}"}),
                FileSystemLoader(str(TEMPLATES)),
            ]
        ),
        autoescape=select_autoescape(),
    )
    env.filters["human_dt"] = lambda value, **kwargs: str(value)
    env.filters["ui_label"] = str
    env.globals["csrf_token"] = lambda *args: "test-csrf"
    template = env.get_template("web/digests.html")

    def render_page(**overrides):
        context = {
            "request": SimpleNamespace(),
            "csrf": "test-csrf",
            "can_view": True,
            "can_create": True,
            "subscriptions": [],
            "available_tasks": [],
            "history": [],
            "runs": [],
            "preview_text": None,
        }
        context.update(overrides)
        return BeautifulSoup(template.render(**context), "html.parser")

    return render_page


@pytest.fixture
def subscription():
    return {
        "id": 31,
        "task_id": 108,
        "title": "Weekly supplier monitoring",
        "period": "week",
        "active": True,
        "status": "active",
        "schedule": "Каждый вторник в 09:00",
        "next_run": "26.01.2027 09:00",
        "last_outcome": "sent",
        "outcome_at": "19.01.2027 09:00",
        "targets": ["Supplier alerts"],
        "can_edit": True,
    }


def test_subscription_list_links_task_and_displays_schedule_delivery_and_targets(render, subscription):
    page = render(subscriptions=[subscription])
    task_link = page.find("a", string=subscription["title"])
    assert task_link is not None
    assert task_link["href"].rstrip("/").endswith("/108")
    text = page.get_text(" ", strip=True)
    for value in (subscription["schedule"], subscription["next_run"], subscription["outcome_at"], "Supplier alerts"):
        assert value in text
    assert "Доставлено" in page.select_one("[data-digest-outcome]").get_text()


def test_add_offers_eligible_tasks_and_all_periods(render, subscription):
    page = render(subscriptions=[subscription], available_tasks=[{"id": 109, "title": "Unsubscribed task"}])
    task_option = page.find("option", string="Unsubscribed task")
    assert task_option is not None
    assert task_option["value"] == "109"
    form = task_option.find_parent("form")
    assert form["method"].lower() == "post"
    assert form["action"] == "/web/digests/subscriptions"
    assert form.find("option", value="108") is None
    assert set(option["value"] for option in form.select('[name="period"] option[value]')) == {
        "day",
        "week",
        "month",
    }
    assert "Добавить рассылку" in page.get_text(" ", strip=True)


@pytest.mark.parametrize(("active", "next_enabled"), [(True, "0"), (False, "1")])
def test_subscription_toggle_submits_opposite_state(render, subscription, active, next_enabled):
    subscription.update(active=active, status="active" if active else "paused")
    page = render(subscriptions=[subscription])
    form = page.find("form", action="/web/digests/subscriptions/31/toggle")
    assert form is not None
    assert form["method"].lower() == "post"
    assert form.find(attrs={"name": "enabled", "value": next_enabled}) is not None
    assert form.find("button", disabled=True) is None


def test_period_edit_preview_and_send_are_scoped_to_subscription(render, subscription):
    page = render(subscriptions=[subscription])
    edit = page.find("form", action="/web/digests/subscriptions/31/edit")
    assert edit is not None
    assert edit["method"].lower() == "post"
    assert edit.select_one('[name="period"] option[selected]')["value"] == "week"
    assert page.find("a", href="/web/digests/preview?subscription_id=31") is not None
    send = page.find("form", action="/web/digests/send-now")
    assert send is not None
    assert send.find("input", attrs={"name": "subscription_id", "value": "31"}) is not None


def test_read_only_user_sees_subscription_and_create_permission_reason(render, subscription):
    subscription.update(active=False, status="paused", can_edit=False)
    page = render(
        can_create=False,
        subscriptions=[subscription],
        available_tasks=[{"id": 109, "title": "Unsubscribed task"}],
    )
    text = page.get_text(" ", strip=True)
    assert subscription["title"] in text
    assert "digestrun.create" in text
    for action in ("/web/digests/subscriptions", "/web/digests/subscriptions/31/toggle"):
        form = page.find("form", action=action)
        assert form is None or form.find("button", disabled=True) is not None


def test_empty_state_explains_when_there_are_no_subscriptions_or_eligible_tasks(render):
    text = render().get_text(" ", strip=True)
    assert "Рассылок пока нет" in text
    assert "Нет задач с доступными результатами без рассылки" in text


def test_missing_view_permission_hides_subscriptions(render, subscription):
    page = render(can_view=False, can_create=False, subscriptions=[subscription])
    text = page.get_text(" ", strip=True)
    assert subscription["title"] not in text
    assert "digestrun.view" in text


def test_history_identifies_legacy_summary_as_unsent(render):
    created_at = datetime(2027, 1, 19, 9, tzinfo=timezone.utc)
    legacy = SimpleNamespace(
        id=1,
        period="custom",
        period_start=created_at.date(),
        period_end=created_at.date(),
        status="built",
        channel="web",
        agent_task_id=None,
        chat_id=None,
        llm_cost=None,
        created_at=created_at,
        content="Stored task summary",
        error=None,
    )
    page = render(runs=[legacy])
    text = page.get_text(" ", strip=True)
    assert "Сводка задачи · без отправки" in text
    assert "Stored task summary" in text


def test_delivery_failure_history_displays_task_period_and_error(render):
    page = render(
        history=[
            {
                "task_title": "Failed supplier digest",
                "period": "week",
                "status": "failed",
                "error": "Provider rejected target",
                "created_at": datetime(2027, 1, 19, 9, tzinfo=timezone.utc),
            }
        ]
    )
    text = page.get_text(" ", strip=True)
    assert "Failed supplier digest" in text
    assert "Provider rejected target" in text
    assert "ошибка" in text.lower()


def test_linkage_toggles_digest_and_no_subscription_links_to_center():
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=select_autoescape())
    env.filters["human_dt"] = lambda value, **kwargs: str(value)
    template = env.get_template("web/_task_digest_link.html")
    assert not template.render(digest_link=None).strip()
    page = BeautifulSoup(
        template.render(
            digest_link={
                "href": "/web/digests",
                "label": "выключена",
                "action_label": "Включить рассылку",
                "active": False,
                "last_sent": None,
                "subscription_id": None,
                "can_toggle": False,
            }
        ),
        "html.parser",
    )
    assert "Рассылка:" in page.get_text() and "Включить рассылку" in page.get_text()
    assert page.find("a")["href"] == "/web/digests"
    assert not page.find("form")

    active = BeautifulSoup(
        template.render(
            csrf="token",
            digest_link={
                "label": "ежедневно",
                "period_label": "ежедневно",
                "action_label": "Отключить рассылку",
                "active": True,
                "last_sent": None,
                "subscription_id": 7,
                "can_toggle": True,
            },
        ),
        "html.parser",
    )
    form = active.find("form")
    assert form["action"] == "/web/digests/subscriptions/7/toggle"
    assert form.find("input", {"name": "enabled"})["value"] == "0"
    assert "Отключить рассылку" in form.get_text() and "ежедневно" in active.get_text()

    paused = BeautifulSoup(
        template.render(
            csrf="token",
            digest_link={
                "label": "выключена",
                "period_label": "ежедневно",
                "action_label": "Включить рассылку",
                "active": False,
                "last_sent": None,
                "subscription_id": 7,
                "can_toggle": True,
            },
        ),
        "html.parser",
    )
    assert paused.find("input", {"name": "enabled"})["value"] == "1"
    assert "Включить рассылку" in paused.find("form").get_text()
