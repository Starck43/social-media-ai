"""P20-T21: Today dashboard cleanup, task/inbox filtering, CSS variable compliance, and Ask Agent dock context."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from app.services.workspace.today import (
    TodayProjection,
    build_today_dock_context,
    clear_today_state_for_tests,
)

from tests.unit_web.test_p20_t07_today_home import ALL_RIGHTS, FakePerms, FakeTodayRepository, _render_dashboard

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _reset_today_state():
    clear_today_state_for_tests()
    yield
    clear_today_state_for_tests()


@pytest.mark.asyncio
async def test_today_plan_excludes_undated_and_future_tasks_and_includes_calendar():
    now = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)

    class CalRepo(FakeTodayRepository):
        async def today_calendar_events(self, workspace_id, start_utc, end_utc, *, tz_name="Europe/Moscow"):
            return [{"id": "ev1", "title": "Встреча по макетам", "time": "10:00", "provider": "Яндекс Календарь"}]

    repo = CalRepo(
        planner_tasks=[
            NS(
                id=1,
                tenant_id=7,
                owner_user_id=10,
                assignee_id=10,
                status="todo",
                due_date=date(2026, 12, 2),
                due_at=datetime(2026, 12, 2, 12, 0, tzinfo=timezone(timedelta(hours=3))),
                title_encrypted="Сегодняшняя задача",
                recurrence_source="planner",
            ),
            NS(
                id=2,
                tenant_id=7,
                owner_user_id=10,
                assignee_id=10,
                status="todo",
                due_date=date(2026, 12, 1),
                due_at=None,
                title_encrypted="Просроченная задача",
                recurrence_source="planner",
            ),
            NS(
                id=3,
                tenant_id=7,
                owner_user_id=10,
                assignee_id=10,
                status="todo",
                due_date=None,
                due_at=None,
                title_encrypted="Задача без срока из бэклога",
                recurrence_source="planner",
            ),
            NS(
                id=4,
                tenant_id=7,
                owner_user_id=10,
                assignee_id=10,
                status="todo",
                due_date=date(2026, 12, 5),
                due_at=None,
                title_encrypted="Будущая задача",
                recurrence_source="planner",
            ),
            NS(
                id=11,
                tenant_id=7,
                owner_user_id=10,
                title="Запуск сегодня",
                canonical_task=True,
                trigger_exists=True,
                trigger_enabled=True,
                trigger_next=datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc),
            ),
            NS(
                id=12,
                tenant_id=7,
                owner_user_id=10,
                title="Запуск через неделю",
                canonical_task=True,
                trigger_exists=True,
                trigger_enabled=True,
                trigger_next=datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc),
            ),
        ],
    )
    perms = FakePerms(ALL_RIGHTS, is_owner=True, workspace_role="OWNER")
    snap = await TodayProjection(
        workspace_id=7,
        user_id=10,
        perms=perms,
        repository=repo,
        now=now,
        tz="Europe/Moscow",
    ).snapshot(merged_results=[])

    titles = [item["title"] for item in snap["by_key"]["today_plan"]["items"]]
    assert "Встреча по макетам" in titles
    assert "Сегодняшняя задача" in titles
    assert "Просроченная задача" in titles
    assert "Запуск сегодня" in titles
    assert "Задача без срока из бэклога" not in titles
    assert "Будущая задача" not in titles
    assert "Запуск через неделю" not in titles

    # Timed items appear in chronological order before undated items.
    times = [item["time_label"] for item in snap["by_key"]["today_plan"]["items"]]
    assert times[:3] == ["10:00", "12:00", "15:00"]
    assert times[-1] == "—"


@pytest.mark.asyncio
async def test_awaiting_reply_excludes_fyi_and_outbound_and_formats_sender():
    now = datetime(2026, 12, 2, 6, 5, tzinfo=timezone.utc)  # 09:05 MSK
    repo = FakeTodayRepository(
        unread_threads=[
            NS(
                id=10,
                tenant_id=7,
                is_archived=False,
                unread_count=1,
                channel="email",
                subject_encrypted="Стоимость комплектации?",
                latest_inbound_sender="Анна Миронова",
                last_direction="inbound",
                last_message_at=now,
                unavailable_at=None,
            ),
            NS(
                id=11,
                tenant_id=7,
                is_archived=False,
                unread_count=1,
                channel="email",
                subject_encrypted="Квитанция об оплате",
                latest_inbound_sender="no-reply@example.com",
                last_direction="inbound",
                last_message_at=now,
                unavailable_at=None,
            ),
            NS(
                id=12,
                tenant_id=7,
                is_archived=False,
                unread_count=1,
                channel="telegram",
                subject_encrypted="Уже отвеченный диалог",
                latest_inbound_sender="Павел",
                last_direction="outbound",
                last_message_at=now,
                unavailable_at=None,
            ),
        ]
    )
    perms = FakePerms(ALL_RIGHTS, is_owner=True, workspace_role="OWNER")
    snap = await TodayProjection(
        workspace_id=7,
        user_id=10,
        perms=perms,
        repository=repo,
        now=now,
        tz="Europe/Moscow",
    ).snapshot(merged_results=[])

    replies = snap["by_key"]["awaiting_reply"]["items"]
    assert len(replies) == 1
    assert replies[0]["sender_name"] == "Анна Миронова"
    assert replies[0]["avatar_initials"] == "АМ"
    assert replies[0]["channel_label"] == "Почта"
    assert replies[0]["time_label"] == "09:05"


@pytest.mark.asyncio
async def test_today_dashboard_removes_chat_buttons_preserves_css_vars_and_builds_dock_context():
    now = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)
    repo = FakeTodayRepository(
        brief={
            "tenant_id": 7,
            "id": "2026-12-02",
            "title": "Пока вас не было",
            "summary": "Есть задачи и переписка",
            "social_results": 6,
            "window": "2026-12-01 — 2026-12-02",
            "created_at": now,
        },
        pending_actions=[
            NS(
                id=31,
                tenant_id=7,
                status="PENDING",
                capability="telegram.send",
                approved_user_id=10,
                payload={"destination_id": "Рабочий чат", "text": "Отчёт готов"},
                payload_hash="a" * 64,
                created_at=now,
            )
        ],
        unread_threads=[
            NS(
                id=44,
                tenant_id=7,
                is_archived=False,
                unread_count=1,
                channel="email",
                subject_encrypted="Нужны два варианта предложения",
                latest_inbound_sender="Анна Миронова",
                last_message_at=now,
                unavailable_at=None,
            )
        ],
        planner_tasks=[
            NS(
                id=55,
                tenant_id=7,
                owner_user_id=10,
                assignee_id=10,
                status="todo",
                due_date=date(2026, 12, 1),
                due_at=None,
                title_encrypted="Проверить смету",
                recurrence_source="planner",
            )
        ],
        personal_connections=[
            NS(platform="telegram", state="reauth", needs_action=True, can_connect=True),
        ],
    )
    perms = FakePerms(ALL_RIGHTS, is_owner=True, workspace_role="OWNER")
    snap = await TodayProjection(
        workspace_id=7,
        user_id=10,
        perms=perms,
        repository=repo,
        now=now,
        tz="Europe/Moscow",
    ).snapshot(merged_results=[])

    runs_24h = [
        {
            "run_id": 77,
            "task_id": 8,
            "title": "Обзор Telegram",
            "at": now.isoformat(),
            "origin": "manual",
            "origin_label": "Ручной запуск",
            "source_label": "Telegram",
            "scenario": "Обзор обсуждений",
            "observed": None,
            "outcome": "failed",
            "outcome_label": "Ошибка",
        }
    ]
    dock_ctx = build_today_dock_context(snap, runs_24h)
    labels = [s["label"] for s in dock_ctx["suggestions"]]
    assert any("Обзор Telegram" in lbl for lbl in labels)
    assert any("Проверить решение" in lbl for lbl in labels)
    assert any("Анна Миронова" in lbl for lbl in labels)
    assert any("просроченные" in lbl.lower() for lbl in labels)
    assert any("Исправить" in lbl for lbl in labels)

    html = _render_dashboard(
        snap,
        perms=perms,
        recent_runs_24h=runs_24h,
        today_date_label="среда, 2 декабря 2026 г.",
        today_dock=dock_ctx,
    )
    for forbidden in (
        "Открыть чат с агентом",
        "Обсудить в чате",
        "Начните с разговора",
        "data-home-chat",
        "data-home-pipeline",
        "data-home-tasks",
        "Стартовая страница →",
        "#214c39",
        "#f2f5f2",
        "#2e6b4e",
    ):
        assert forbidden not in html

    assert "среда, 2 декабря 2026 г." in html
    # T132 unifies the old absence and rolling-24h cards, without implying a last-visit timestamp.
    assert "Что требует внимания" in html
    assert "Перейти в чат" in html
    assert html.count('data-today-section="recent_results"') == 1
    assert "План на сегодня" in html
    assert "data-object-context" in html
    assert 'data-context-type="page"' in html
    assert 'data-context-id="today"' in html
    assert "data-dock-context-data" in html
    assert "Анна Миронова" in html

    css_src = (ROOT / "app/static/css/work-redesign.css").read_text(encoding="utf-8")
    for hex_color in ("#214c39", "#f2f5f2", "#2e6b4e"):
        assert hex_color not in css_src


def test_dock_and_page_templates_expose_context_and_suggestions():
    dock_html = (ROOT / "app/web/templates/web/_chat_dock.html").read_text(encoding="utf-8")
    assert "data-dock-suggestions-wrap" in dock_html
    assert "data-dock-suggestions" in dock_html
    assert "data-dock-section-defaults" in dock_html
    assert "data-dock-chip-summary" in dock_html

    for tpl in (
        "app/web/templates/web/task_hub_detail.html",
        "app/web/templates/web/communications.html",
        "app/web/templates/web/analytics_detail.html",
    ):
        src = (ROOT / tpl).read_text(encoding="utf-8")
        assert "data-object-context" in src, tpl
        assert "data-dock-context-data" in src, tpl

    chat_py = (ROOT / "app/web/chat.py").read_text(encoding="utf-8")
    assert 'elif isinstance(boundary, str) and boundary.strip() and boundary.strip() != "cloud":' in chat_py


@pytest.mark.asyncio
async def test_chat_send_allows_empty_context_with_cloud_boundary_and_blocks_local_only():
    import sys
    import types

    from fastapi import HTTPException
    from test_p20_t08_chat_workspace import _load_chat_module

    async def fake_resolve(context_type, context_id, boundary):
        raise AssertionError("resolve_context must not be called when context_type and context_id are empty")

    chat_mod, turns = _load_chat_module(resolve_fn=fake_resolve)
    orig_ws_mod = sys.modules.get("app.services.knowledge.workspace")
    ws_mod = types.ModuleType("app.services.knowledge.workspace")
    ws_mod.resolve_context = fake_resolve
    sys.modules["app.services.knowledge.workspace"] = ws_mod

    try:
        req = NS(
            headers={"x-requested-with": "XMLHttpRequest", "accept": "application/json"},
            state=NS(web_user=NS(id=7), tenant_id=12, memberships=[], web_perms=NS(can_open_chat=True)),
            session={},
        )
        resp = await chat_mod.chat_send(
            req,
            text="Что важно сделать сегодня?",
            token="valid-csrf",
            context_type="",
            context_id="",
            boundary="cloud",
            conversation="main",
        )
        assert resp.status_code == 200
        assert turns and "Что важно сделать сегодня?" in turns[0]["text"]

        with pytest.raises(HTTPException) as exc_info:
            await chat_mod.chat_send(
                req,
                text="Локальный вопрос",
                token="valid-csrf",
                context_type="",
                context_id="",
                boundary="local_only",
                conversation="main",
            )
        assert exc_info.value.status_code == 403
    finally:
        if orig_ws_mod is not None:
            sys.modules["app.services.knowledge.workspace"] = orig_ws_mod
        else:
            sys.modules.pop("app.services.knowledge.workspace", None)
