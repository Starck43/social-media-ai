"""Source detail rendering and the lazy editor. No application or database startup."""

from types import SimpleNamespace as NS

import pytest
from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader, select_autoescape

from tests.unit_web.test_p22_t48_source_management import TEMPLATES, _connection, _detail_context, _source

__source_only__ = True


def render(name="source_detail", **flags):
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape())
    env.filters.update(human_dt=str, ui_label=str)
    env.globals.update(static_v=lambda path: "/static/" + path, url_for=lambda endpoint, path: "/static/" + path)
    source = _source(7, 'Канал "Новости"')
    context = _detail_context(source, dialog_view=False)
    context.update(
        section="sources",
        user=NS(username="Мария", has_admin_access=lambda: False),
        request=NS(query_params={}),
        members=[NS(id=3, username="Мария"), NS(id=4, username="Иван")],
        mode=NS(
            key="pull",
            label="Автоматически",
            hint="Способ чтения зависит от платформы, действий задачи и доступных подключений.",
            is_push=False,
        ),
    )
    context.update(flags)
    return env.get_template("web/" + name + ".html").render(**context)


def test_active_source_with_paused_collection_and_no_explicit_links():
    page = render(is_ready=False, readiness_hint="Все задачи по этому источнику на паузе.")
    assert page.count("<title>") == 1
    assert "Включён" in page and "на паузе." in page and "задач для всех активных источников" in page
    assert 'href="/web/tasks"' in page
    assert 'class="source-stats">' in page and "последних анализов · 0" not in page
    sidebar = BeautifulSoup(page, "html.parser").select_one(".source-detail-sidebar")
    assert "Автоматически" in sidebar.get_text() and "Владелец workspace" not in page
    assert "<select" not in page and page.count("data-popover-select") == 2


def test_read_only_does_not_reveal_task_counts_or_controls():
    page = render(
        can_update=False,
        can_view_tasks=False,
        can_delete=False,
        schedules=[NS(name="Hidden schedule")],
    )
    assert "Нет доступа к просмотру задач." in page
    assert "Hidden schedule" not in page and "ui-count" not in page
    assert 'href="/web/tasks"' not in page and "задач для всех активных источников" not in page
    assert "source-settings-form" not in page and "source-deletion" not in page
    assert 'href="#source-settings"' not in page


def test_blocker_is_visible_text_and_orphan_is_not_silently_reassigned():
    page = render(delete_blocker="Занят", orphaned_owner_id=21)
    doc = BeautifulSoup(page, "html.parser")
    assert "Сохранение не изменит привязку." in doc.select_one(".source-settings-form").get_text()
    assert not doc.select('[name="token_owner"], [name="mode"], [data-vk-reconnect]')
    assert "Личное подключение" not in doc.select_one(".source-detail-sidebar").get_text()
    assert doc.select_one('.source-deletion button[disabled][title="Занят"]')
    assert ">Занят</p>" in page and "data-source-review" not in page


def test_other_members_connection_cannot_be_reauthorized():
    page = render(owner_connection=_connection(), source_owner_id=3, owner_label="Мария")
    assert "попросите владельца" in page and "/connections/vk/authorize" not in page
    assert "data-vk-reconnect" not in page


@pytest.mark.parametrize("dialog", [False, True])
def test_editor_preserves_values_and_dialog_boundary(dialog):
    page = render(
        "_source_detail_body" if dialog else "source_detail",
        dialog_view=dialog,
        can_delete_unprocessed=True,
        is_superuser=True,
        token_owner=NS(id=4),
        source_owner_id=4,
        owner_label="Иван",
        pending_count=12,
        given_up=3,
    )
    assert '<details class="source-stats"' not in page
    assert 'aria-controls="source-waiting"' in page and 'class="source-value">9 ' in page
    assert 'aria-controls="source-stopped"' in page and 'class="source-value">3 ' in page
    doc = BeautifulSoup(page, "html.parser")
    assert doc.select_one('.source-settings-form input[name="tenant_id"][value="7"]')
    assert not doc.select('[name="token_owner"], [name="mode"]')
    assert "Личное подключение" not in doc.select_one(".source-detail-sidebar").get_text()
    assert doc.select_one("#source-detail-body")["data-source-status-label"] == "Включён"
    assert doc.select_one(".source-settings-actions button").get_text(strip=True) == "Сохранить"
    if dialog:
        assert "Включён" not in doc.select_one(".source-overview").get_text()
    else:
        assert "Включён" in doc.select_one(".source-overview").get_text()
    assert page.count("ui-button-primary") == 1
    assert ('hx-target="#source-detail-body"' in page) is dialog
    assert ('name="dialog_view" value="1"' in page) is dialog
    assert page.count("ui-button-danger-quiet") == (0 if dialog else 2)
    assert page.count("data-confirm-title") == (0 if dialog else 2)


@pytest.mark.parametrize("dialog", [False, True])
def test_source_values_and_automatic_owner(dialog):
    from tests.unit_web.test_template_autoescape import Document

    template = "_source_detail_body" if dialog else "source_detail"
    page = render(template, dialog_view=dialog, source_owner_id=None)
    form = page.split('<form method="post" action="/web/sources/7"', 1)[1].split("</form>", 1)[0]
    inputs = [field for field in Document(form).elements("input") if field.get("name")]
    expected = {
        "_csrf": "csrf-token",
        "name": 'Канал "Новости"',
        "external_id": "ext7",
        "platform": "vk",
        "source_type": "user",
        "is_active": "on",
    }
    if dialog:
        expected["dialog_view"] = "1"
    assert len(inputs) == len(expected)
    assert {field["name"]: field.get("value", "on") for field in inputs} == expected
    assert all("disabled" not in field for field in inputs)
    assert "checked" in next(field for field in inputs if field["name"] == "is_active")
    assert "font-mono" in next(field for field in inputs if field["name"] == "external_id")["class"].split()
    assert (
        "Личное подключение" not in BeautifulSoup(page, "html.parser").select_one(".source-detail-sidebar").get_text()
    )
    pinned = render(template, dialog_view=dialog, source_owner_id=4, owner_label="Иван", token_owner=NS(id=4))
    doc = BeautifulSoup(pinned, "html.parser")
    assert "Личное подключение" not in doc.select_one(".source-detail-sidebar").get_text()
    assert not doc.select('[name="token_owner"], [name="mode"]')


def test_platform_icon_exposes_one_label_only_when_standalone():
    icons = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=True).get_template("web/_icons.html").module
    standalone = icons.brand_icon("vk", "ВКонтакте")
    assert 'role="img" aria-label="ВКонтакте"' in standalone and "<title>ВКонтакте</title>" in standalone
    decorative = icons.brand_icon("vk", "ВКонтакте", decorative=True)
    assert 'aria-hidden="true"' in decorative and "<title>" not in decorative and "aria-label" not in decorative


@pytest.mark.parametrize("dialog", [False, True])
def test_metrics_and_task_links_are_scoped_to_the_source(dialog):
    template = "_source_detail_body" if dialog else "source_detail"
    task = NS(
        id=42,
        name="Мониторинг",
        effective_active=False,
        is_active=True,
        cron_label="Ежедневно",
        next_run_label="не запланирован",
    )
    page = render(
        template,
        dialog_view=dialog,
        analytics_count=2,
        recent_count=2,
        can_view_analytics=True,
        schedules=[task],
        sentiment_label="0.50",
        sentiment_history=[dict(analysis_date="16.12.2026", sentiment=0.5)],
    )
    assert 'href="/web/analytics?source_id=7&amp;days=all"' in page
    assert 'aria-controls="source-sentiment"' in page and "16.12.2026" in page and "+0.50" in page
    assert 'aria-controls="source-stopped"' not in page and 'aria-controls="source-waiting"' not in page
    assert "расчётная стоимость" not in page
    assert 'href="/web/tasks/legacy/agent/42"' in page and "Приостановлена · Ежедневно" in page
    denied = render(template, dialog_view=dialog, analytics_count=2, can_view_analytics=False)
    assert "/web/analytics?" not in denied
    empty = render(template, dialog_view=dialog)
    assert "Данных пока нет" in empty and 'class="source-metrics"' not in empty
