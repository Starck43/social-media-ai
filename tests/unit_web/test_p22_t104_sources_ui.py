"""P22-T104: Source catalog & detail UI polish, actions menu, dependent settings, desktop sidebar."""

import ast
import json
from types import SimpleNamespace as NS

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from tests.unit_web.test_p22_t48_source_management import (
    ROOT,
    TEMPLATES,
    _detail_context,
    _source,
    _table_context,
)

__source_only__ = True


def _env() -> Environment:
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape())
    env.filters.update(human_dt=str, ui_label=str)
    env.globals.update(static_v=lambda path: "/static/" + path, url_for=lambda endpoint, path: "/static/" + path)
    return env


def _load_source_rules_helpers():
    """Load pure dependent-field helpers from app/web/sources.py without FastAPI/DB imports."""
    src_path = ROOT / "app/web/sources.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    wanted_assigns = {
        "PLATFORM_SOURCE_TYPE_VALUES",
        "PLATFORM_COLLECTION_MODES",
        "_DEFAULT_COLLECTION_MODES",
    }
    wanted_defs = {
        "allowed_modes_for_platform",
        "allowed_source_types_for_platform",
        "build_source_field_rules",
    }
    selected = []
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id in wanted_assigns:
            selected.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name in wanted_defs:
            selected.append(node)
    mod = ast.Module(body=selected, type_ignores=[])
    ns: dict = {"Any": object}
    exec(compile(mod, str(src_path), "exec"), ns)
    return ns


def test_req1_filter_pill_active_specificity_in_ui_css() -> None:
    css = (ROOT / "app/static/css/ui.css").read_text(encoding="utf-8")
    assert '.ui-shell button.ui-pill-btn[aria-pressed="true"]' in css
    assert ".ui-shell button.ui-pill-btn.is-active" in css
    assert ".ui-shell button.ui-pill-btn:hover" in css


def test_req2_req3_req4_req5_catalog_transparent_actions_menu_no_checked_col_and_consistent_modal() -> None:
    source = _source(3145, "Официальный канал")
    html = _env().get_template("web/sources.html").render(**_table_context(sources=[source]))

    # Req 2: "Сбор данных" table wrap has transparent modifier
    assert "sources-table-wrap--transparent" in html
    sd_css = (ROOT / "app/static/css/sources-dialog.css").read_text(encoding="utf-8")
    assert ".sources-table-wrap--transparent" in sd_css and "background: transparent;" in sd_css

    # Req 3: Row actions grouped inside "Действия" popover menu matching /web/scenarios
    assert "data-source-actions-menu" in html
    assert 'aria-haspopup="menu"' in html
    assert 'id="src-act-3145-popover"' in html
    assert 'role="menu"' in html
    assert html.count('role="menuitem"') >= 3
    assert "<span>Действия</span>" in html
    assert "<span>Карточка источника</span>" in html
    assert "<span>Проверить источник</span>" in html
    assert "<span>Удалить источник</span>" in html

    # Req 4: "Проверен" column is absent from table, while detail card retains last check
    assert ">Проверен<" not in html

    # Req 5: Both title link and "Карточка источника" button open the exact same modal URL
    dialog_url = 'data-source-dialog-url="/web/sources/3145/dialog"'
    assert html.count(dialog_url) == 2
    assert 'href="/web/sources/3145"' in html


@pytest.mark.parametrize("dialog_view", [False, True])
def test_req6_req8_req9_shared_detail_template_paused_tasks_link_header_toggle_and_sidebar(
    dialog_view: bool,
) -> None:
    source = _source(3145, "Паблик новостей")
    paused_task = NS(
        id=11,
        name="Ежедневный сбор",
        is_active=False,
        effective_active=False,
        cron_label="09:00",
        next_run_label="пауза",
    )
    ctx = _detail_context(
        source,
        dialog_view=dialog_view,
        is_ready=False,
        readiness_hint="Все задачи по этому источнику на паузе.",
        schedules=[paused_task],
        can_view_tasks=True,
    )
    ctx.update(
        section="sources",
        user=NS(username="Мария", has_admin_access=lambda: False),
        request=NS(query_params={}),
        members=[NS(id=3, username="Мария")],
        modes=[("pull", "API платформы"), ("push", "Бот-API (Telegram)"), ("user", "Личный аккаунт")],
        mode_labels={"pull": "API платформы", "push": "Бот-API", "user": "Личный аккаунт"},
    )
    template_name = "web/_source_detail_body.html" if dialog_view else "web/source_detail.html"
    html = _env().get_template(template_name).render(**ctx)

    # Req 6: single reused template, "К задачам" visible in paused notice on BOTH page and modal, no "Настройки" button
    assert 'href="#source-settings"' not in html
    assert "Все задачи по этому источнику на паузе." in html
    assert 'href="/web/tasks"' in html
    assert "К задачам" in html
    assert 'data-source-title="Паблик новостей"' in html

    # Req 7: transparent settings panel & serialized dependent field rules
    assert 'class="source-settings-panel"' in html
    assert "data-source-settings-form" in html
    assert "data-source-field-rules=" in html

    # Req 8: toggle renamed "Активен" and placed inside header row alongside "Настройки источника"
    assert "Источник активен" not in html
    header = html.split('class="source-settings-header"', 1)[1].split("</div>", 1)[0]
    assert "Настройки источника" in header
    assert 'name="is_active"' in header
    assert ">Активен<" in header

    # Req 9: sidebar contains "Сбор и доступ" and "Связанные с источником задачи"
    assert 'class="source-workspace-grid"' in html
    sidebar = html.split('<aside class="source-detail-sidebar"', 1)[1].split("</aside>", 1)[0]
    assert "Сбор и доступ" in sidebar
    assert "Связанные с источником задачи" in sidebar


def test_req6_standalone_page_reuses_shared_partial_without_duplication() -> None:
    source_detail_tpl = (TEMPLATES / "web/source_detail.html").read_text(encoding="utf-8")
    assert '{% include "web/_source_detail_body.html" %}' in source_detail_tpl
    assert "Настройки</a>" not in source_detail_tpl
    shell_js = (ROOT / "app/static/js/shell.js").read_text(encoding="utf-8")
    assert "initSourceSettingsForms" in shell_js


def test_req7_dependent_field_rules_exclude_telegram_bot_api_for_vk() -> None:
    helpers = _load_source_rules_helpers()
    assert "push" not in helpers["allowed_modes_for_platform"]("vk")
    assert "push" not in helpers["allowed_modes_for_platform"]("max")
    assert "push" in helpers["allowed_modes_for_platform"]("telegram")

    vk_types = helpers["allowed_source_types_for_platform"]("vk")
    tg_types = helpers["allowed_source_types_for_platform"]("telegram")
    assert "group" in vk_types and "public" in vk_types and "channel" not in vk_types and "supergroup" not in vk_types
    assert "channel" in tg_types and "supergroup" in tg_types and "public" not in tg_types

    platforms = [
        NS(platform_type=NS(db_value="vk")),
        NS(platform_type=NS(db_value="telegram")),
        NS(platform_type=NS(db_value="max")),
    ]
    source_types = [
        NS(db_value=v) for v in ("user", "group", "public", "channel", "supergroup", "chat", "drive_folder")
    ]
    modes = [("pull", "API"), ("push", "Бот-API"), ("user", "Личный")]
    rules = helpers["build_source_field_rules"](platforms, source_types, modes)

    # Serializes cleanly to JSON and encodes exact dependent rules
    encoded = json.loads(json.dumps(rules))
    assert encoded["platforms"]["vk"]["modes"] == ["pull", "user"]
    assert encoded["platforms"]["telegram"]["modes"] == ["pull", "push", "user"]
    assert encoded["platforms"]["max"]["modes"] == ["pull", "user"]
    assert "channel" not in encoded["platforms"]["vk"]["source_types"]
    assert "public" not in encoded["platforms"]["telegram"]["source_types"]
    assert encoded["push_modes"] == ["push"]


def test_req7_and_req9_source_detail_css_rules() -> None:
    css = (ROOT / "app/static/css/source-detail.css").read_text(encoding="utf-8")
    assert ".sources-detail .source-settings-panel" in css
    assert "background: transparent;" in css
    assert ".sources-detail--page .source-detail-sidebar" in css
    assert "border-inline-start: 1px solid var(--color-border);" in css
    assert "@media (min-width: 64rem)" in css
    assert ".sources-detail [data-popover-option][disabled]" in css
