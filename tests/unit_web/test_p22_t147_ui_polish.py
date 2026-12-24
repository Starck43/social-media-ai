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
    html = _render_dashboard(snapshot)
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


# ── AC 6: Embedded task drawer renders header pills inside panel ────────────


def test_task_hub_detail_renders_header_pills_when_embedded():
    tpl = (ROOT / "app/web/templates/web/task_hub_detail.html").read_text(encoding="utf-8")
    marker = '{% if embedded_editor %}\n        {% include "web/_task_header_pills.html" %}\n        {% endif %}'
    assert marker in tpl
    assert tpl.index(marker) < tpl.index('<div class="task-workspace-toolbar">')
