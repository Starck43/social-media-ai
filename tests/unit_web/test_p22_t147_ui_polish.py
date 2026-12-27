"""P22-T147: Sources icons/mobile fit, compact Tasks filters & Today/Drawer UI polish."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS

from bs4 import BeautifulSoup

from app.services.workspace.today_agenda import describe
from tests.unit_web.test_p20_t07_today_home import _render_dashboard
from tests.unit_web.test_p22_t41_task_edit_ux import _common_ctx, _templates

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)


def _render_sources_table(sources):
    env = _templates()
    tpl = env.from_string(
        "{% set catalog = true %}{% set show_lane = false %}{% set show_created = false %}"
        '{% include "web/_sources_table.html" %}'
    )
    return tpl.render(
        sources=sources,
        source_connections={},
        stale_sources=None,
        service_only_source_ids=set(),
        source_task_counts={},
        delete_blockers={},
        lane_tasks={},
        selectable=set(),
        perms=NS(can=lambda *_: True),
        csrf="tok",
        return_to="/web/sources",
        is_superuser=False,
        filter_tenant_id=None,
        _tz="Europe/Moscow",
    )


def _render_task_hub(*, filters=(), decisions=None, items=()):
    env = _templates()
    tpl = env.get_template("web/task_hub.html")
    ctx = {
        **_common_ctx(),
        "page": {
            "scope": "mine",
            "status_filter": "open",
            "priority_filter": "",
            "filters": list(filters),
            "can_team": True,
            "items": list(items),
            "next_before_id": None,
        },
        "active_filters": list(filters),
        "decisions": decisions if decisions is not None else {"items": [], "total": 0},
        "can_create": True,
        "boundary": "cloud",
    }
    return tpl.render(**ctx)


# ── AC 1: Sources table platform icons & mobile responsive CSS ──────────────


def test_sources_table_uses_platform_icons_with_fallback():
    sources = [
        NS(
            id=1,
            name="Анна Стрижова",
            external_id="annastrizhovadesign",
            is_active=True,
            last_checked=NOW,
            owner_task_id=None,
            platform=NS(name="ВКонтакте", platform_type=NS(db_value="vk")),
            source_type=NS(db_value="user", display_name="Пользователь"),
        ),
        NS(
            id=2,
            name="Новости",
            external_id="@news",
            is_active=False,
            last_checked=None,
            owner_task_id=None,
            platform=NS(name="Telegram", platform_type=NS(db_value="telegram")),
            source_type=NS(db_value="channel", display_name="Канал"),
        ),
        NS(
            id=3,
            name="Отчёты 1С",
            external_id="odata",
            is_active=True,
            last_checked=None,
            owner_task_id=None,
            platform=NS(name="1С:Предприятие OData", platform_type=NS(db_value="onec")),
            source_type=NS(db_value="page", display_name="Страница"),
        ),
        NS(
            id=4,
            name="Неизвестная система",
            external_id="custom",
            is_active=True,
            last_checked=None,
            owner_task_id=None,
            platform=NS(name="Custom Feed", platform_type=NS(db_value="custom_unknown")),
            source_type=NS(db_value="page", display_name="Страница"),
        ),
    ]
    dom = BeautifulSoup(_render_sources_table(sources), "html.parser")
    cells = dom.select("td.sources-table-platform")
    assert len(cells) == 4
    assert cells[0].select_one("svg.ui-brand") is not None
    assert cells[0].select_one(".ui-platform-icon")["title"] == "ВКонтакте"
    assert cells[1].select_one("svg.ui-brand") is not None
    assert cells[2].select_one("svg.ui-icon") is not None
    assert cells[2].select_one(".ui-platform-icon")["aria-label"] == "1С:Предприятие OData"
    assert "Custom Feed" in cells[3].get_text(strip=True)

    css = (ROOT / "app/static/css/sources-dialog.css").read_text(encoding="utf-8")
    assert ".source-catalog .sources-table-wrap {\n        overflow-x: hidden;" in css
    assert "grid-template-areas:" in css
    assert "min-width: 0;" in css


# ── AC 2 & 3: Tasks compact pills, missing filters, empty decisions noise ───


def test_task_hub_pill_filters_and_empty_decisions_hidden_by_default():
    html = _render_task_hub(decisions={"items": [], "total": 0})
    dom = BeautifulSoup(html, "html.parser")

    labels = [el.get("data-task-filter") for el in dom.select("label.ui-pill-btn.task-hub-facet")]
    assert labels == ["today", "overdue", "scheduled", "important", "commitments", "decisions"]
    assert "Ждут моего решения · нет" not in html
    assert dom.select_one('label.ui-pill-btn.task-hub-facet input[type="checkbox"].sr-only') is not None

    filtered_html = _render_task_hub(filters=["decisions"], decisions={"items": [], "total": 0})
    assert "Ждут моего решения · нет" in filtered_html
    filtered_dom = BeautifulSoup(filtered_html, "html.parser")
    decisions_label = filtered_dom.select_one('label[data-task-filter="decisions"]')
    assert "is-active" in (decisions_label.get("class") or [])

    css = (ROOT / "app/static/css/task-list.css").read_text(encoding="utf-8")
    assert "flex: 1 1 14rem;" in css
    assert ".task-hub-row-actions > .task-hub-expand-btn" in css
    assert "margin-left: auto;" in css


def test_task_and_scenario_headers_share_backgroundless_layout_and_compact_transparent_create_btn():
    tasks_html = _render_task_hub(decisions={"items": [], "total": 0})
    tasks_dom = BeautifulSoup(tasks_html, "html.parser")
    task_btn = tasks_dom.select_one("header.shell-page-heading #page-actions a.task-hub-new-btn")
    assert task_btn is not None
    task_classes = set(task_btn.get("class") or [])
    assert {"ui-button", "ui-header-create-btn", "task-hub-new-btn"} <= task_classes
    assert "ui-button-primary" not in task_classes
    assert task_btn.get_text(strip=True) == "Новая"

    env = _templates()
    scenarios_html = env.get_template("web/scenarios.html").render(
        **{
            **_common_ctx(),
            "section": "scenarios",
            "has_scenarios": True,
            "can_create": True,
            "can_update": True,
            "can_delete": True,
            "can_create_task": True,
            "is_superuser": False,
            "total_count": 0,
            "my_count": 0,
            "templates_count": 0,
            "scenario_groups": [],
            "section_services": [],
            "connector_states": {},
        }
    )
    scenarios_dom = BeautifulSoup(scenarios_html, "html.parser")
    sc_btn = scenarios_dom.select_one("header.shell-page-heading #page-actions a.scenario-hub-new-btn")
    assert sc_btn is not None
    sc_classes = set(sc_btn.get("class") or [])
    assert {"ui-button", "ui-header-create-btn", "scenario-hub-new-btn"} <= sc_classes
    assert "ui-button-primary" not in sc_classes
    assert sc_btn.get_text(strip=True) == "Новый"

    ui_css = (ROOT / "app/static/css/ui.css").read_text(encoding="utf-8")
    assert ".ui-header-create-btn {" in ui_css
    btn_rule = ui_css.split(".ui-shell .ui-header-create-btn,\n.ui-header-create-btn {", 1)[1].split("}", 1)[0]
    assert "background: transparent;" in btn_rule
    assert "height: 30px;" in btn_rule
    heading_rule = ui_css.split(
        'body:is([data-shell-section="tasks"], [data-shell-section="scenarios"], [data-shell-section="sources"]) '
        ".shell-page-heading:has(~ :is(.task-hub, .scenario-hub, .source-catalog, .source-workspace-grid)) {",
        1,
    )[1].split("}", 1)[0]
    assert "background: transparent;" in heading_rule
    assert "border: 0;" in heading_rule
    assert "padding: 0;" in heading_rule


def test_task_card_notes_visibility_unconfigured_badge_and_modal_chrome():
    from tests.unit_web.test_p22_t135_task_context import render as render_detail

    no_notes_dom = BeautifulSoup(
        render_detail(query={"tab": "manage"}, task_overrides={"has_notes": False}), "html.parser"
    )
    notes_btn = no_notes_dom.select_one("[data-notes-open]")
    assert notes_btn is not None and notes_btn.has_attr("hidden")

    with_notes_dom = BeautifulSoup(
        render_detail(query={"tab": "manage"}, task_overrides={"has_notes": True}), "html.parser"
    )
    notes_btn_visible = with_notes_dom.select_one("[data-notes-open]")
    assert notes_btn_visible is not None and not notes_btn_visible.has_attr("hidden")

    unconfigured_dom = BeautifulSoup(
        render_detail(query={"edit": "1"}, draft=False, task_overrides={"plan_values": {}, "editor_draft": {}}),
        "html.parser",
    )
    unconfigured_pill = unconfigured_dom.select_one("#task-editor-automation .task-hub-pill--unconfigured")
    assert unconfigured_pill is not None
    assert unconfigured_pill.get_text(strip=True) == "Не настроено"
    assert "task-hub-pill--scenario" not in (unconfigured_pill.get("class") or [])

    draft_dom = BeautifulSoup(render_detail(query={"edit": "1"}, draft=True), "html.parser")
    draft_pill = draft_dom.select_one("#task-editor-automation .task-hub-pill--draft")
    assert draft_pill is not None
    assert draft_pill.get_text(strip=True) == "Черновик"

    # Top sidebar collapse toggle removed from both card header and modal dialog header;
    # right sidebars use panel-right icon instead of close cross.
    assert no_notes_dom.select_one("[data-task-context-toggle]") is None
    assert no_notes_dom.select_one("[data-dialog-context-toggle]") is None
    for close_btn in no_notes_dom.select(".task-methodology-head .ui-sidebar-close"):
        svg_html = str(close_btn.select_one("svg"))
        assert "M14.5 5v14" in svg_html  # panel-right icon path

    editor_css = (ROOT / "app/static/css/task-editor.css").read_text(encoding="utf-8")
    assert (
        'body[data-shell-section="tasks"][data-embedded="1"] .task-workspace-grid.ui-divider-t {\n'
        "    border-top: 0;\n"
        "    padding-block-start: 0;\n"
        "}"
    ) in editor_css
    assert ".task-editor-dialog:not(.task-editor-dialog--centered) .task-dialog-back-icon {" in editor_css

    guide = (ROOT / "docs/product/UI_STYLE_GUIDE.md").read_text(encoding="utf-8")
    assert "## 8. Docked Right Sidebar ↔ Mobile Modal" in guide
    assert "## 9. Canonical Modal Dialog" in guide
    assert "sidebar_close_button" in guide


# ── AC 4 & 5: Today run button, team/personal icons, checkbox borders ───────


def _today_item(
    task_id: int,
    *,
    bucket: str = "today",
    priority: str = "medium",
    visibility: str = "private",
    is_done: bool = False,
    is_paused: bool = False,
    has_scenario: bool = False,
    run_revision: int | None = None,
    recurring: bool = False,
    actor_state: str = "",
):
    row = NS(
        id=task_id,
        status="done" if is_done else "todo",
        paused_at=NOW if is_paused else None,
        priority=priority,
        visibility=visibility,
        version=1,
        may_complete=not is_done,
        delegable=has_scenario and not is_done and not is_paused,
        canonical_task=True,
        has_scenario=has_scenario,
        run_revision=run_revision,
        active_run=None,
        trigger_exists=recurring,
        trigger_enabled=recurring,
        recurrence_source="planner",
    )
    meta = describe(row, NS(due_at=None, due_date=None, recurrence=None), NOW) or {}
    return {
        "item_key": f"plan:task:1:{task_id}",
        "id": task_id,
        "title": f"Задача {task_id}",
        "href": f"/web/tasks/{task_id}",
        "is_done": is_done,
        "actor_state": actor_state,
        "agenda_bucket": bucket,
        "priority": priority,
        "priority_label": meta.get("priority_label", "Высокий"),
        "deadline_label": "23.12, 15:00" if bucket == "overdue" else "",
        "recurring": recurring,
        "last_run_exists": False,
        "next_run_label": "",
        "is_team": visibility in {"shared", "workspace"},
        "can_complete": not is_done and not is_paused,
        "can_reopen": is_done,
        "can_delegate": has_scenario and not is_done and not is_paused,
        "has_scenario": has_scenario,
        "run_revision": run_revision,
        "active_run": None,
        "task_version": 1,
        "canonical": True,
        "is_paused": is_paused,
        "time_label": "—",
    }


def test_today_run_button_icons_checkbox_states_and_overdue_priority():
    overdue_item = _today_item(
        1, bucket="overdue", priority="critical", visibility="shared", has_scenario=True, run_revision=3
    )
    today_personal = _today_item(
        2, bucket="today", priority="medium", visibility="private", has_scenario=True, run_revision=5
    )
    snoozed_item = _today_item(
        3, bucket="snoozed", priority="low", visibility="private", is_paused=True, actor_state="snoozed"
    )
    done_item = _today_item(4, bucket="completed", is_done=True)

    snapshot = {
        "workspace_id": 1,
        "user_id": 10,
        "scope": "mine",
        "include_dismissed": False,
        "by_key": {
            "brief": {"status": "ok", "brief": {"status": "ok", "time_label": "12:04", "warnings": []}},
            "today_plan": {
                "status": "ok",
                "items": [],
                "hidden_count": 0,
                "meta": {
                    "agenda": {
                        "overdue": [overdue_item],
                        "today": [today_personal],
                        "completed": [done_item],
                        "snoozed": [snoozed_item],
                    }
                },
            },
            "needs_action": {"status": "ok", "meta": {}},
            "awaiting_reply": {"title": "Ждут ответа", "status": "ok", "items": []},
            "decisions": {"title": "Ждут решения", "status": "ok", "items": []},
            "attention": {"status": "ok", "items": []},
        },
    }
    html = _render_dashboard(snapshot, run_key="render-one")
    dom = BeautifulSoup(html, "html.parser")

    # Run modal included on dashboard and run buttons shown regardless of schedule.
    assert dom.select_one("dialog[data-task-run-modal]") is not None
    assert (
        dom.select_one('[data-today-item="plan:task:1:1"] form[action="/web/tasks/1/run"] button[data-today-run="1"]')
        is not None
    )
    assert (
        dom.select_one('[data-today-item="plan:task:1:2"] form[action="/web/tasks/2/run"] button[data-today-run="2"]')
        is not None
    )

    keys = [field["value"] for field in dom.select('form[data-task-run-form] input[name="request_key"]')]
    assert keys == ["render-one-1", "render-one-2"]
    next_page = BeautifulSoup(_render_dashboard(snapshot, run_key="render-two"), "html.parser")
    assert [field["value"] for field in next_page.select('form[data-task-run-form] input[name="request_key"]')] == [
        "render-two-1",
        "render-two-2",
    ]

    no_key = BeautifulSoup(_render_dashboard(snapshot), "html.parser")
    assert no_key.select_one("form[data-task-run-form]") is None
    assert no_key.select_one('a[data-today-run="1"]')["href"] == "/web/tasks/1#task-editor-automation"

    # Team vs personal icon markers instead of "Командная" text.
    team = dom.select_one('[data-today-item="plan:task:1:1"] [data-today-task-team]')
    personal = dom.select_one('[data-today-item="plan:task:1:2"] [data-today-task-personal]')
    assert team is not None and team["aria-label"] == "Командная задача"
    assert personal is not None and personal["aria-label"] == "Личная задача"
    assert "Командная" not in dom.select_one('[data-today-item="plan:task:1:1"] .today-row-meta').get_text()

    # Overdue priority pill shown.
    prio = dom.select_one('[data-today-item="plan:task:1:1"] [data-today-overdue-priority="critical"]')
    assert prio is not None and "Критический приоритет" in prio.get_text()

    # Checkbox status classes.
    assert dom.select_one('[data-today-item="plan:task:1:1"] .today-check-wrap--status-overdue') is not None
    assert dom.select_one('[data-today-item="plan:task:1:3"] .today-check-wrap--status-snoozed') is not None
    assert dom.select_one('[data-today-item="plan:task:1:4"] .today-check-wrap--status-done') is not None

    css = (ROOT / "app/static/css/today-agenda.css").read_text(encoding="utf-8")
    assert "border-color: transparent;" in css
    assert ".today-check-wrap--status-overdue .sc-choice-circle" in css
    assert ".today-check-wrap--status-snoozed .sc-choice-circle" in css
    assert ".today-check-wrap--status-done .sc-choice-circle" in css


# ── AC 6: Embedded task drawer renders header pills once inside panel ──────


def test_task_hub_detail_renders_header_pills_when_embedded():
    from tests.unit_web.test_p22_t41_task_edit_ux import _detail_ctx

    env = _templates()
    tpl = env.get_template("web/task_hub_detail.html")

    emb_dom = BeautifulSoup(tpl.render(**{**_detail_ctx(), "embedded_editor": True}), "html.parser")
    assert len(emb_dom.select(".task-drawer-top-bar")) == 1
    assert len(emb_dom.select("#task-pill-priority-trigger")) == 1
    assert emb_dom.select_one(".task-drawer-shell .task-drawer-top-bar") is not None
    assert emb_dom.select_one(".shell-page-heading .task-drawer-top-bar") is None

    page_dom = BeautifulSoup(tpl.render(**{**_detail_ctx(), "embedded_editor": False}), "html.parser")
    assert len(page_dom.select(".task-drawer-top-bar")) == 1
    assert len(page_dom.select("#task-pill-priority-trigger")) == 1
    assert page_dom.select_one(".shell-page-heading .task-drawer-top-bar") is not None
    assert page_dom.select_one(".task-drawer-shell .task-drawer-top-bar") is None


# ── AC 4 backend: today_agenda.decorate_tasks scenario & fail-closed gating ─


def test_decorate_tasks_exposes_scenario_active_run_and_gates_run_revision(monkeypatch):
    import asyncio

    from app.services import task_editor_drafts
    from app.services.planner import canonical_tasks
    from app.services.workspace import task_hub, today_agenda

    class _FakeResult:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return list(self._rows)

    class _FakeSession:
        async def scalars(self, _stmt):
            return _FakeResult([])

        async def execute(self, _stmt):
            return _FakeResult([])

    async def _fake_can_edit(_session, row, _identity):
        return row.id != 2

    async def _fake_drafts(*_args, **_kwargs):
        return set(), False

    async def _fake_scenarios(_session, _identity, _task_ids):
        return {
            1: {"has_scenario": True, "scenario_name": "Sc 1", "run_revision": 7},
            2: {"has_scenario": True, "scenario_name": "Sc 2", "run_revision": 5},
            3: {"has_scenario": True, "scenario_name": "Sc 3", "run_revision": 4},
        }

    async def _fake_active_runs(_session, _task_ids):
        return {1: {"id": 99, "status": "running", "status_label": "Выполняется", "progress": None}}

    monkeypatch.setattr(canonical_tasks.task_service, "action_allowed", lambda *_: True)
    monkeypatch.setattr(canonical_tasks.task_service, "_can_edit", _fake_can_edit)
    monkeypatch.setattr(task_editor_drafts, "setup_draft_affordances", _fake_drafts)
    monkeypatch.setattr(task_hub, "_task_scenarios", _fake_scenarios)
    monkeypatch.setattr(task_hub, "_active_runs", _fake_active_runs)

    rows = [
        NS(
            id=1, status="in_progress", paused_at=None, recurrence=None, recurrence_source="planner", occurrence_index=0
        ),
        NS(
            id=2, status="in_progress", paused_at=None, recurrence=None, recurrence_source="planner", occurrence_index=0
        ),
        NS(id=3, status="in_progress", paused_at=NOW, recurrence=None, recurrence_source="planner", occurrence_index=0),
        NS(id=4, status="todo", paused_at=None, recurrence=None, recurrence_source="planner", occurrence_index=0),
    ]
    details = asyncio.run(today_agenda.decorate_tasks(_FakeSession(), rows, (1, 10, set()), now=NOW))

    assert details[1]["has_scenario"] is True
    assert details[1]["run_revision"] == 7
    assert details[1]["active_run"]["id"] == 99

    # Fail-closed: viewer without edit permission or paused task never gets run_revision.
    assert details[2]["has_scenario"] is True
    assert details[2]["run_revision"] is None
    assert details[3]["has_scenario"] is True
    assert details[3]["run_revision"] is None

    assert details[4]["has_scenario"] is False
    assert details[4]["run_revision"] is None
    assert details[4]["active_run"] is None
