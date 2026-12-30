"""Rendered checks for P22-T48: source management from the catalog and wizard.

The standalone list links to contextual creation without embedding a form.
The task wizard still opens a compact platform-filtered dialog.
P22-T102 moved the full list from Settings to `/web/sources` under «Агент»;
old `?tab=sources` bookmarks redirect to the gated page. The detail page loses its «create task» shortcut,
names only explicitly linked tasks and offers VK authorization when the owner's
key needs action.

These are rendered-template checks: no runtime import, no database. Routes are
asserted by their templates and by the small source-level guards below.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, StrictUndefined, select_autoescape

__source_only__ = True

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "app/web/templates"


class Perms:
    def __init__(self, allow: bool = True) -> None:
        self.allow = allow

    def can(self, model, verb):
        return self.allow

    def can_manage_workspace(self, tenant_id):
        return True


def _source(source_id: int, name: str, platform: str = "vk", **extra) -> NS:
    values = dict(
        id=source_id,
        name=name,
        external_id=f"ext{source_id}",
        is_active=True,
        created_at=datetime(2026, 12, 1, 9, 0),
        owner_task_id=None,
        tenant_id=7,
        params={},
        platform=NS(
            id=1 if platform == "vk" else 2,
            name="ВКонтакте" if platform == "vk" else "Telegram",
            platform_type=NS(db_value=platform),
        ),
        source_type=NS(db_value="user", display_name="Пользователь"),
    )
    values.update(extra)
    return NS(**values)


def _connection(**extra) -> NS:
    values = dict(
        platform="vk",
        state="reauth",
        tone="bad",
        label="Нужен вход",
        detail="Ключ VK истёк",
        needs_action=True,
        can_connect=True,
    )
    values.update(extra)
    return NS(**values)


@pytest.fixture
def env() -> Environment:
    environment = Environment(
        loader=ChoiceLoader(
            [
                DictLoader({"web/base.html": "<html><body>{% block content %}{% endblock %}</body></html>"}),
                FileSystemLoader(TEMPLATES),
            ]
        ),
        autoescape=select_autoescape(["html"]),
        undefined=StrictUndefined,
    )
    environment.filters["human_dt"] = lambda value, tz=None: value.strftime("%d.%m.%Y") if value else "—"
    environment.filters["ui_label"] = lambda value: str(value)
    return environment


def _table_context(**extra) -> dict:
    context = dict(
        sources=[],
        source_connections={},
        service_only_source_ids=set(),
        connection_banners=[],
        lane_tasks={},
        delete_blockers={},
        stale_sources=None,
        is_superuser=False,
        tenants=[],
        filter_tenant_id=None,
        perms=Perms(),
        csrf="csrf-token",
        _tz="Europe/Moscow",
        return_to="/web/sources",
        dialog_mode=False,
        show_created=True,
        show_lane=True,
        flashes=[],
    )
    context.update(extra)
    return context


def _detail_context(source: NS, **extra) -> dict:
    context = dict(
        source=source,
        filter_tenant_id=None,
        mode=NS(key="pull", label="Публичный сбор", hint="Читает открытые данные", is_push=False),
        modes=[("pull", "hint")],
        mode_labels={"pull": "Публичный сбор"},
        members=[],
        token_owner=None,
        source_owner_id=None,
        source_owner=None,
        orphaned_owner_id=None,
        owner_label="Владелец workspace",
        owner_connection=None,
        schedules=[],
        can_view_tasks=True,
        delete_blocker=None,
        can_update=True,
        can_delete=True,
        can_delete_unprocessed=False,
        is_superuser=False,
        is_ready=True,
        readiness_hint="",
        pending_count=0,
        given_up=0,
        analytics_count=0,
        recent_count=0,
        sentiment_label="—",
        cost_usd=0.0,
        last_checked_label="—",
        platforms=[NS(id=1, name="ВКонтакте", platform_type=NS(db_value="vk"))],
        source_types=[NS(db_value="user", display_name="Пользователь")],
        csrf="csrf-token",
        viewer_id=1,
        flashes=[],
        dialog_view=True,
    )
    context.update(extra)
    return context


def _assert_review(page: str, source_id: int) -> None:
    marker = f'<form method="post" action="/web/sources/{source_id}/delete"'
    assert page.count(marker) == 1
    form = page.split(marker, 1)[1].split("</form>", 1)[0]
    assert f'data-source-review="/web/sources/{source_id}/delete-review"' in form
    assert 'type="hidden" name="confirmation" value=""' in form
    assert 'name="_csrf" value="csrf-token"' in form
    assert "data-confirm=" in form


def test_dialog_lists_the_compact_columns_only(env: Environment) -> None:
    """The wizard dialog shows name/platform/type/status/delete, nothing else."""
    page = env.get_template("web/_sources_dialog_content.html").render(
        **_table_context(
            platform="vk",
            sources=[_source(1, "Стена сообщества")],
            show_created=False,
            show_lane=False,
            dialog_mode=True,
            table_id="sources-dialog-table",
            show_flashes=True,
            return_to="/web/sources/dialog?platform=vk",
        )
    )
    assert "Стена сообщества" in page
    assert "ВКонтакте" in page
    assert "Пользователь" in page
    assert "активен" in page
    for heading in ("Название", "Платформа", "Тип", "Статус"):
        assert heading in page
    for absent in ("Внешний ID", "Доступ", "Режим", "Создан", "Поиск задачи"):
        assert absent not in page
    assert 'data-source-dialog-url="/web/sources/1/dialog"' in page
    _assert_review(page, 1)
    assert 'hx-post="/web/sources/1/delete"' in page
    assert 'name="return_to" value="/web/sources/dialog?platform=vk"' in page


def test_dialog_platform_note_names_the_filter(env: Environment) -> None:
    page = env.get_template("web/_sources_dialog_content.html").render(
        **_table_context(
            platform="telegram",
            sources=[],
            show_created=False,
            show_lane=False,
            dialog_mode=True,
            table_id="sources-dialog-table",
        )
    )
    assert "Источники выбранной платформы (Telegram)" in page
    assert "Для этой платформы пока нет источников." in page


def test_sources_page_keeps_creation_fields_out_of_the_catalog(env: Environment) -> None:
    """The list renders read/delete controls without embedding the creation form."""
    source = _source(3, "Рабочая стена")
    page = env.get_template("web/sources.html").render(**_table_context(sources=[source]))
    assert source.name in page
    assert 'action="/web/sources"' not in page
    assert 'name="external_id"' not in page
    assert "Добавить источник" not in page
    assert "Пока нет источников" not in page
    _assert_review(page, 3)
    assert "data-source-check" in page and "data-source-catalog" in page
    assert 'data-source-dialog-url="/web/sources/3/dialog"' in page
    assert 'name="return_to" value="/web/sources"' in page
    assert "Проверен" not in page and "Создан" not in page
    assert "hx-post" not in page


def test_schedule_links_use_the_agent_namespace(env: Environment) -> None:
    source = _source(3, "Рабочая стена", owner_task_id=7)
    task = NS(id=7, name="Поиск", effective_active=True, cron_label="09:00", next_run_label="завтра")
    listing = env.get_template("web/sources.html").render(**_table_context(sources=[source], lane_tasks={7: task}))
    detail = env.get_template("web/_source_detail_body.html").render(**_detail_context(source, schedules=[task]))
    for page in (listing, detail):
        assert 'href="/web/tasks/legacy/agent/7"' in page
        assert 'href="/web/tasks/7"' not in page


def test_sources_page_empty_state_points_to_source_creation(env: Environment) -> None:
    page = env.get_template("web/sources.html").render(**_table_context())
    assert 'href="/web/sources/new"' in page
    assert "Создать источник" in page
    assert "Создать задачу" not in page


def test_settings_has_no_sources_tab_and_old_bookmark_redirects(env: Environment) -> None:
    settings = (TEMPLATES / "web/settings.html").read_text()
    assert "'sources': 'Источники'" not in settings
    assert "tab == 'sources'" not in settings
    assert 'include "web/_sources_table.html"' not in settings
    assert 'include "web/_sources_dialog.html"' not in settings
    assert "sources-dialog.js" not in settings
    # Connections reuses the dialog styles, without mounting a second source catalog.
    head = settings.split("{% block extra_head %}", 1)[1].split("{% endblock %}", 1)[0]
    render_head = env.from_string('{% extends "web/base.html" %}{% block content %}' + head + "{% endblock %}")
    for tab in ("account", "notifications", "connections", "workspace", "team", "channels", "models"):
        assets = render_head.render(tab=tab, static_v=lambda path: "/static/" + path)
        assert assets.count("/static/css/sources-dialog.css") == int(tab == "connections")
    tabs = (ROOT / "app/web/settings.py").read_text()
    assert '"sources",' not in tabs
    assert 'elif tab == "sources"' not in tabs
    assert "_sources_overview" not in tabs
    assert 'request.query_params.get("tab") == "sources"' in tabs
    assert 'RedirectResponse("/web/sources", status_code=302)' in tabs


def test_catalog_table_opens_the_same_edit_dialog(env: Environment) -> None:
    page = env.get_template("web/_sources_table.html").render(
        **_table_context(sources=[_source(4, "Канал новостей", platform="telegram")])
    )
    assert "Создан" in page
    assert 'data-source-dialog-url="/web/sources/4/dialog"' in page
    assert 'name="return_to" value="/web/sources"' in page
    assert 'action="/web/sources/4/delete"' in page


def test_blocked_delete_control_keeps_the_trash_icon(env: Environment) -> None:
    page = env.get_template("web/_sources_table.html").render(
        **_table_context(sources=[_source(3, "Анна Стрижова")], delete_blockers={3: "Занят задачей"})
    )
    blocked = page.split('class="sources-delete"', 1)[1].split("</button>", 1)[0]
    assert "<svg" in blocked


def test_detail_review_is_separate_from_the_in_dialog_editor(env: Environment) -> None:
    source = _source(4, "Канал новостей")
    template = env.get_template("web/_source_detail_body.html")
    _assert_review(template.render(**_detail_context(source, dialog_view=False)), 4)
    for flags in (
        {"dialog_view": True},
        {"dialog_view": False, "can_delete": False},
        {"dialog_view": False, "delete_blocker": "Занят"},
    ):
        page = template.render(**_detail_context(source, **flags))
        assert "data-source-review" not in page and 'name="confirmation"' not in page


@pytest.mark.parametrize("wizard", [False, True])
def test_review_controls_require_permission_and_unblocked_source(env: Environment, wizard: bool) -> None:
    template = env.get_template("web/_sources_dialog_content.html" if wizard else "web/sources.html")
    source = _source(4, "Канал новостей")
    for flags in ({"perms": Perms(False)}, {"delete_blockers": {4: "Занят"}}):
        page = template.render(**_table_context(sources=[source], platform="vk", **flags))
        assert "Канал новостей" in page
        assert 'action="/web/sources/4/delete"' not in page
        assert "data-source-review" not in page and 'name="confirmation"' not in page


def test_wizard_link_opens_the_dialog_in_page() -> None:
    automation = (TEMPLATES / "web/_task_editor_automation.html").read_text()
    assert "social.sources(" in automation
    automation = (TEMPLATES / "web/_social_fields.html").read_text()
    assert "data-sources-dialog-open" in automation
    assert 'data-sources-dialog-url="/web/sources/dialog?platform=' in automation
    assert "{{ (selected|first|default(''))|urlencode }}" in automation
    assert "Управление источниками" in automation
    link = automation.split("data-sources-dialog-open", 1)[1].split("</button>", 1)[0]
    assert 'target="_blank"' not in link
    assert 'href="/sources"' not in link


def test_wizard_page_carries_the_dialog_and_its_script() -> None:
    quick = (TEMPLATES / "web/task_quick_create.html").read_text()
    assert 'include "web/_sources_dialog.html"' in quick
    assert "js/sources-dialog.js" in quick
    assert "css/sources-dialog.css" in quick


def test_detail_offers_vk_authorization_when_the_key_needs_action(env: Environment) -> None:
    page = env.get_template("web/_source_detail_body.html").render(
        **_detail_context(_source(5, "Стена"), source_owner_id=1, owner_connection=_connection())
    )
    sidebar = page.split('<aside class="source-detail-sidebar"', 1)[1].split("</aside>", 1)[0]
    assert "Внешние источники" in sidebar
    assert "Режим сбора" in sidebar and "Личное подключение" not in sidebar
    assert 'href="/connections/vk/authorize?next=/web/sources/5"' in sidebar
    assert "Войти в VK заново" in sidebar


def test_detail_hides_the_vk_button_when_nothing_needs_action(env: Environment) -> None:
    page = env.get_template("web/_source_detail_body.html").render(
        **_detail_context(
            _source(6, "Стена"),
            owner_connection=_connection(state="connected", tone="ok", label="Подключено", needs_action=False),
        )
    )
    assert "/connections/vk/authorize" not in page
    assert "Подключить VK" not in page


def test_detail_lists_only_explicitly_linked_tasks(env: Environment) -> None:
    page = env.get_template("web/_source_detail_body.html").render(**_detail_context(_source(7, "Стена")))
    assert "Связанные с источником задачи" in page
    assert "Задач, в которых указан этот источник, пока нет." in page
    assert "Создать задачу для источника" not in page
    assert "source_id=" not in page and "Добавить задачу" not in page


def _automation_context(platform: str, can_connect: bool) -> dict:
    return dict(
        values={"platform": platform},
        task_type="social",
        editing_task=False,
        compose_editor=False,
        automation={
            "platforms": {"vk": "VK", "telegram": "Telegram"},
            "sources": [],
            "scenarios": [],
            "can_digest": True,
            "can_create_scenario": False,
            "connections": [],
        },
        selected_sources=[],
        timezone_name="Europe/Moscow",
        plan_preview=None,
        return_href="/web/tasks/new",
        embedded_editor=False,
        human_fields=True,
        can_connect=can_connect,
        perms=Perms(can_connect),
        configured_sources_preview=[],
    )


@pytest.mark.parametrize("can_connect", [False, True])
def test_wizard_dialog_url_carries_the_platform_that_opened_it(env: Environment, can_connect: bool) -> None:
    """A Telegram wizard must not fall back to the first platform in the dict."""
    telegram = env.get_template("web/_task_editor_automation.html").render(
        **_automation_context("telegram", can_connect)
    )
    assert ('data-source-connect="telegram"' in telegram) is can_connect
    trigger = telegram.split("data-sources-dialog-open", 1)[1].split("</button>", 1)[0]
    assert "platform=telegram" in trigger
    assert "platform=vk" not in trigger


def test_wizard_script_retargets_the_source_dialog_on_platform_change() -> None:
    """The radio is client state: the open handler needs the current platform."""
    js = (ROOT / "app/static/js/task-editor.js").read_text()
    assert "// The source dialog is filtered" in js.split("function updateChoices()", 1)[1]
    block = js.split("// The source dialog is filtered", 1)[1].split("let visibleSources", 1)[0]
    assert "data-sources-dialog-open" in block
    assert 'searchParams.set("platform", platform)' in block


@pytest.mark.parametrize("dialog_view", [False, True])
def test_source_sidebar_links_canonical_task_once(env: Environment, dialog_view: bool) -> None:
    task = NS(id=2, name="Сводка", href="/web/tasks/2", effective_active=True, caption="Без расписания")
    context = _detail_context(_source(2939, "Стена"), canonical_tasks=[task], dialog_view=dialog_view)
    detail = env.get_template("web/_source_detail_body.html").render(**context)
    assert detail.count('href="/web/tasks/2"') == 1
    assert 'href="/web/tasks/legacy/agent/2"' not in detail
    assert '<span class="ui-count">1</span>' in detail


def test_source_readiness_canonical_only():
    import ast
    import asyncio
    import builtins
    from unittest.mock import AsyncMock

    path = ROOT / "app/web/sources.py"
    tree = ast.parse(path.read_text())
    selected = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "_readiness"]
    assert len(selected) == 1
    bindings = {
        "app.services.social.connections": NS(_platform_key=lambda source: source.platform.platform_type.db_value),
        "app.services.social.telegram_modes": NS(is_bot_push=lambda params: False),
    }

    def isolated_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name in bindings and level == 0:
            return bindings[name]
        return builtins.__import__(name, globals, locals, fromlist, level)

    status = AsyncMock(return_value=None)
    namespace = {
        "__builtins__": dict(vars(builtins), __import__=isolated_import),
        "source_connection_status": status,
    }
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), namespace)
    readiness = namespace["_readiness"]
    source = _source(2939, "Стена")
    task = {"effective_active": True}
    assert asyncio.run(readiness(source, [], canonical_tasks=[task])) == (True, "")
    status.assert_awaited_once_with(source)
    task["effective_active"] = False
    ready, hint = asyncio.run(readiness(source, [], canonical_tasks=[task]))
    assert not ready and "нет активного расписания" in hint
    assert status.await_count == 1
