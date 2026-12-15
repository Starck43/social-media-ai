"""Source detail rendering and the lazy editor. No application or database startup."""

from types import SimpleNamespace as NS

import pytest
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
        modes=[("pull", "API"), ("user", "Аккаунт")],
        mode_labels={"pull": "API платформы", "user": "Личный аккаунт"},
    )
    context.update(flags)
    return env.get_template("web/" + name + ".html").render(**context)


def test_active_source_with_paused_collection_and_no_explicit_links():
    page = render(is_ready=False, readiness_hint="Все задачи по этому источнику на паузе.")
    assert page.count("<title>") == 1
    assert "Включён" in page and "на паузе." in page and "задач для всех активных источников" in page
    assert 'href="/web/tasks"' in page
    assert 'class="source-stats">' in page and "последних анализов · 0" not in page
    assert "Автоматически" in page and "Владелец workspace" not in page
    assert "<select" not in page and page.count("data-popover-select") == 4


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
    page = render(delete_blocker="Занят", orphaned_owner_id=21, owner_connection=_connection(), source_owner_id=3)
    assert 'name="token_owner" value="21"' in page and 'data-popover-option="21" aria-selected="true"' in page
    assert "попросите владельца" in page and "/connections/vk/authorize" not in page
    assert ">Занят</p>" in page and "data-source-review" not in page


@pytest.mark.parametrize("dialog", [False, True])
def test_editor_preserves_values_and_dialog_boundary(dialog):
    page = render(
        "_source_detail_body" if dialog else "source_detail",
        dialog_view=dialog,
        can_delete_unprocessed=True,
        is_superuser=True,
        token_owner=NS(id=4),
        pending_count=12,
        given_up=3,
    )
    assert 'class="source-stats" open' in page
    assert 'class="text-2xl">9</p>' in page and 'class="text-2xl">3' in page
    assert 'name="tenant_id" value="7"' in page and 'name="token_owner" value="4"' in page
    assert page.count("ui-button-primary") == 1
    assert ('hx-target="#source-detail-body"' in page) is dialog
    assert ('name="dialog_view" value="1"' in page) is dialog
    assert page.count("ui-button-danger-quiet") == (0 if dialog else 2)
    assert page.count("data-confirm-title") == (0 if dialog else 2)
