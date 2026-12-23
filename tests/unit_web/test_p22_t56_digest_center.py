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
    for value in (subscription["schedule"], subscription["outcome_at"], "Supplier alerts"):
        assert value in text
    assert "Доставлено" in page.select_one("[data-digest-outcome]").get_text()


@pytest.mark.parametrize("active,editable", [(True, True), (True, False), (False, True)])
def test_history_preview_and_stop_are_the_only_delivery_controls(render, subscription, active, editable):
    subscription.update(active=active, can_edit=editable)
    page = render(subscriptions=[subscription], available_tasks=[{"id": 109, "title": "Other task"}])
    assert "временно приостановлены" in page.get_text()
    assert subscription["next_run"] not in page.get_text()
    assert page.find("a", href="/web/digests/preview?subscription_id=31")
    forms = page.select('form[action^="/web/digests"]')
    if active and editable:
        assert len(forms) == 1
        assert forms[0]["action"] == "/web/digests/subscriptions/31/toggle"
        assert forms[0].select_one('input[name="enabled"]')["value"] == "0"
        assert forms[0].select_one('input[name="_csrf"]')["value"] == "test-csrf"
    else:
        assert not forms


def test_empty_state_explains_the_pause(render):
    page = render()
    assert "Рассылок пока нет" in page.get_text()
    assert "временно приостановлены" in page.get_text()
    assert not page.select('form[action^="/web/digests"]')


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


def test_task_link_can_only_stop_an_existing_subscription():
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
    assert not page.get_text(strip=True)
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
    assert not paused.find("form")
    assert "Включить рассылку" not in paused.get_text()
