"""DB-exempt unit tests for P22-T51: task wizard, periods, multi-platform, edit UX & agent draft handoff."""

from __future__ import annotations

__source_only__ = True

import json
import shutil
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import pytest
from cryptography.fernet import Fernet
from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import ValidationError
from starlette.datastructures import FormData

from app.core.config import settings
from app.core.pii import encrypt_pii
from app.integrations.catalog import PLATFORM_PROVIDERS
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.social.platform_config import catalog_platform_config
from app.services.social.tg_client import TelegramClient
from app.services.social.vk_client import VKClient
from app.services.task_editor_drafts import MARKER, clean_fields
from app.services.task_parameters import ReadWindow
from app.services.task_plans import (
    TaskPlanError,
    apply_parsed_task_plan,
    materialize_task_plan_window,
    parse_task_plan,
)
from app.services.task_run_operations import date_window
from app.types import PlatformType
from app.web import chat as web_chat
from app.web import task_compose, task_editor
from app.web.task_surface import _editor_error, _form_values

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _pii_key(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())


def _templates() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(ROOT / "app" / "web" / "templates")),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.filters["ui_label"] = str
    env.filters["urlencode"] = lambda value: quote(str(value), safe="")
    env.filters["human_dt"] = lambda value, tz=None: (
        f"{value:%d.%m %H:%M}" if hasattr(value, "strftime") else str(value)
    )
    env.globals["static_v"] = lambda path: f"/static/{path}"
    env.globals["url_for"] = lambda _name, path="": f"/static/{path}"
    env.globals["csrf_token"] = lambda request=None: "test-csrf"
    return env


def _base_detail_ctx(
    *,
    plan_values: dict | None = None,
    has_scenario: bool = False,
    scenario_name: str = "",
    editor_draft: dict | None = None,
    editable: bool = True,
    with_dialog: bool = True,
) -> dict:
    actions = []
    if editable:
        actions.append({"reference": "edit", "label": "Редактировать"})
    if with_dialog:
        actions.append(
            {
                "reference": "open_task_chat",
                "label": "Чат с агентом",
                "conversation": "task:2",
                "href": "/web/chat?conversation=task:2",
            }
        )
    from tests.unit_web.test_p22_t41_task_edit_ux import _common_ctx

    return {
        **_common_ctx(),
        "request": SimpleNamespace(
            query_params={"edit": "1"},
            state=SimpleNamespace(web_perms=set()),
        ),
        "csrf": "test-csrf",
        "current_user": SimpleNamespace(id=1, username="owner"),
        "task": {
            "id": 2,
            "version": 4,
            "title": "Мониторинг Анны Стрижовой",
            "description": "Собирать свежие публикации пользователя VK",
            "status": "todo",
            "status_label": "Ожидает",
            "priority": "medium",
            "priority_label": "Обычный",
            "visibility": "private",
            "visibility_label": "Личная",
            "assignee_id": 1,
            "timezone": "Europe/Moscow",
            "can_share": True,
            "recurrence": None,
            "has_scenario": has_scenario,
            "scenario_name": scenario_name,
            "plan_values": plan_values or {},
            "editor_draft": editor_draft or {},
            "source_names": ["Анна Стрижова"] if plan_values else [],
            "task_type_label": "Мониторинг соцсетей" if plan_values else "Выполнить вручную",
            "platform_label": "ВКонтакте" if plan_values else "",
            "trigger": (
                {"enabled": True, "cron": "0 9 * * *", "schedule_label": "Ежедневно 09:00"} if plan_values else None
            ),
            "participants": [],
            "due_input": "",
            "due_time_input": "",
        },
        "actions": {"version": 4, "actions": actions, "pending_decisions": [], "latest_run": None},
        "receipts": [],
        "can_manage": editable,
        "members": [{"id": 1, "username": "owner"}],
        "automation": {
            "platforms": {"vk": "ВКонтакте", "telegram": "Telegram", "max": "MAX"},
            "source_types": task_editor.PLATFORM_SOURCE_TYPES,
            "sources": [
                {
                    "id": 10,
                    "name": "Анна Стрижова",
                    "platform": "vk",
                    "source_type": "user",
                    "source_type_label": "Пользователь",
                    "query_anchor": False,
                },
                {
                    "id": 20,
                    "name": "Канал новостей TG",
                    "platform": "telegram",
                    "source_type": "channel",
                    "source_type_label": "Канал",
                    "query_anchor": False,
                },
            ],
            "scenarios": [(5, "Разбор упоминаний"), (9, "Сводка конкурентов")],
            "can_digest": True,
            "can_create_scenario": True,
        },
        "form_values": {},
        "form_error": None,
        "edit_step": "main",
        "embedded_editor": False,
        "setup_saved": False,
    }


def _stored_plan_revision(plan_dict: dict):
    encrypted = encrypt_pii(json.dumps({"plan": plan_dict}))
    return SimpleNamespace(revision=3, definition_encrypted=encrypted)


# ---------------------------------------------------------------------------
# Req 1: Re-opening wizard checks ONLY matching source types (not all VK defaults)
# ---------------------------------------------------------------------------


def test_req1_derive_source_types_and_wizard_reopen_checks_only_user():
    sources = [
        {"id": 10, "name": "Анна Стрижова", "platform": "vk", "source_type": "user"},
    ]
    assert task_editor._derive_source_types(sources) == ["user"]
    assert task_editor._derive_source_types([*sources, {"source_type": "search"}]) == ["user"]

    env = _templates()
    html = env.get_template("web/_task_editor_automation.html").render(
        values={
            "task_type": "social",
            "platform": "vk",
            "platforms": ["vk"],
            "source_ids": ["10"],
            "source_types": ["user"],
            "window_type": "since",
            "start_date": "2026-04-01",
            "scenario_id": "",
        },
        task_type="social",
        human_fields=False,
        editing_task=SimpleNamespace(id=2, version=4),
        selected_sources={"10"},
        timezone_name="Europe/Moscow",
        automation={
            "platforms": {"vk": "ВКонтакте", "telegram": "Telegram", "max": "MAX"},
            "source_types": task_editor.PLATFORM_SOURCE_TYPES,
            "sources": [
                {
                    "id": 10,
                    "name": "Анна Стрижова",
                    "platform": "vk",
                    "source_type": "user",
                    "source_type_label": "Пользователь",
                    "query_anchor": False,
                }
            ],
            "scenarios": [(5, "Разбор упоминаний")],
            "can_digest": True,
            "can_create_scenario": False,
        },
    )
    assert 'name="source_ids" value="10" checked' in html
    assert 'name="source_types"' not in html
    assert "Пользователь" in html and "Типы источников" not in html


@pytest.mark.asyncio
async def test_req1_read_editor_plan_derives_exact_bound_source_type():
    stored = _stored_plan_revision(
        {
            "bindings": [
                {
                    "name": "source_10",
                    "resource_id": 10,
                    "capability": "vk.posts.read",
                    "credential_pin": {"kind": "vk_credential", "selection": {"mode": "api"}},
                }
            ],
            "steps": [
                {
                    "name": "collect",
                    "operation": "social.collect",
                    "bindings": ["source_10"],
                    "parameters": {
                        "collection": {
                            "version": 1,
                            "content_types": ["posts"],
                            "engagement_types": [],
                            "limit": 1000,
                            "queries": [],
                            "queries_match": "any",
                            "discovery": {"people": False, "communities": False, "queries": [], "queries_match": "any"},
                            "comments": {"max_per_post": 100, "total": 2000},
                            "candidates": {"limit": 100, "confirm": "manual"},
                        },
                        "window": {"type": "since", "start": "2026-04-01"},
                    },
                }
            ],
            "trigger": {"type": "once"},
        }
    )
    fake_sources = [
        {
            "id": 10,
            "name": "Анна Стрижова",
            "platform": "vk",
            "source_type": "user",
            "external_id": "not-projected",
            "pin": {"secret": "not-projected"},
        }
    ]
    with (
        patch.object(task_editor.execution_plan_service, "_revision", AsyncMock(return_value=stored)),
        patch.object(task_editor, "_sources", AsyncMock(return_value=fake_sources)) as source_reader,
    ):
        task = SimpleNamespace(id=2)
        values, sources = await task_editor.read_editor_plan(object(), task, identity=(1, 1, "admin"), detail=True)
        assert sources == [{"name": "Анна Стрижова", "source_type": "user", "source_type_label": "Пользователь"}]
        source_reader.assert_awaited_once()
        readonly, denied = await task_editor.read_editor_plan(object(), task, identity=(1, 2, "viewer"))
        assert readonly["plan_readonly"] == "yes" and denied == []
        assert "queries" not in readonly
        source_reader.assert_awaited_once()
        source_reader.return_value = []
        readonly, denied = await task_editor.read_editor_plan(object(), task, identity=(1, 2, "admin"), detail=True)
        assert readonly["plan_readonly"] == "yes" and denied == []
        assert "queries" not in readonly
    assert values["source_types"] == ["user"]
    assert values["window_type"] == "since"
    assert values["start_date"] == "2026-04-01"
    assert values["platforms"] == ["vk"]


# ---------------------------------------------------------------------------
# Req 2: Collection period «Начиная с» (since) + «Между датами» (fixed) & L1/L2 dedup
# ---------------------------------------------------------------------------


def test_req2_read_window_and_task_plans_since_fixed_and_legacy_rolling():
    w_since = ReadWindow.model_validate({"type": "since", "start": "2026-04-01"})
    assert w_since.type == "since"
    assert w_since.start == date(2026, 4, 1)
    assert w_since.end is None

    with pytest.raises(ValidationError):
        ReadWindow.model_validate({"type": "since"})
    with pytest.raises(ValidationError):
        ReadWindow.model_validate({"type": "since", "start": "2026-04-01", "end": "2026-04-05"})

    eff = datetime(2026, 4, 10, 9, 0, tzinfo=timezone.utc)
    assert date_window(w_since, eff) == (date(2026, 4, 1), date(2026, 4, 10))
    # Future start date clamps end to start
    assert date_window(ReadWindow(type="since", start=date(2026, 4, 15)), eff) == (
        date(2026, 4, 15),
        date(2026, 4, 15),
    )

    plan = parse_task_plan(
        {
            "version": 1,
            "platforms": ["vk", "telegram"],
            "source_scope": "selected",
            "source_ids": [10, 20],
            "collection": {"queries": []},
            "window": {"type": "since", "start": "2026-04-01"},
            "trigger": {"type": "once"},
        }
    )
    assert plan.window.type == "since"
    assert plan.window.start == date(2026, 4, 1)
    assert plan.window.end is None

    projected = apply_parsed_task_plan({}, plan, job_type="collect")
    assert projected["cli_dates"] == {"start_date": "2026-04-01", "end_date": None}

    materialized = materialize_task_plan_window(projected, eff, timezone="UTC")
    assert materialized["task_plan"]["window"] == {
        "type": "fixed",
        "start": "2026-04-01",
        "end": "2026-04-10",
    }
    assert materialized["cli_dates"] == {"start_date": "2026-04-01", "end_date": "2026-04-10"}

    # Invalid since with end rejected in task_plans too
    with pytest.raises(TaskPlanError):
        parse_task_plan(
            {
                "version": 1,
                "platforms": ["vk"],
                "source_scope": "selected",
                "source_ids": [10],
                "window": {"type": "since", "start": "2026-04-01", "end": "2026-04-05"},
                "trigger": {"type": "once"},
            }
        )

    # Legacy rolling remains parseable for stored plans
    legacy = parse_task_plan(
        {
            "version": 1,
            "platforms": ["vk"],
            "source_scope": "selected",
            "source_ids": [10],
            "window": {"type": "rolling", "days": 7},
            "trigger": {"type": "once"},
        }
    )
    assert legacy.window.type == "rolling"


def test_req2_l1_l2_incremental_dedup_on_rerun_for_vk_and_telegram():
    # Materialize a real `since` plan window into cli_dates and verify VK/Telegram
    # watermarks narrow re-runs without re-fetching already collected posts.
    eff = datetime(2026, 4, 10, 9, 0, tzinfo=timezone.utc)
    materialized = materialize_task_plan_window(
        {
            "task_plan": {
                "version": 1,
                "platforms": ["vk", "telegram"],
                "source_scope": "selected",
                "source_ids": [10, 20],
                "collection": {},
                "window": {"type": "since", "start": "2026-04-01"},
                "trigger": {"type": "once"},
            }
        },
        eff,
        timezone="UTC",
    )
    cli_dates = materialized["cli_dates"]
    assert cli_dates == {"start_date": "2026-04-01", "end_date": "2026-04-10"}

    vk_client = VKClient.__new__(VKClient)
    vk_client.platform = SimpleNamespace(params={"api_version": "5.199"})
    vk_client._token = lambda: "svc-token"
    vk_client._parse_owner_id = lambda ext_id, st: -123

    first_source = SimpleNamespace(
        external_id="id123",
        source_type="user",
        last_checked=None,
        params={"cli_dates": dict(cli_dates)},
    )
    first_params = vk_client._build_params(first_source, "wall.get")
    first_start_ts = int(datetime(2026, 4, 1, 0, 0, tzinfo=timezone.utc).timestamp())
    assert first_params["start_time"] == first_start_ts

    rerun_dt = datetime(2026, 4, 8, 12, 0, tzinfo=timezone.utc)
    rerun_source = SimpleNamespace(
        external_id="id123",
        source_type="user",
        last_checked=rerun_dt,
        params={"cli_dates": dict(cli_dates)},
    )
    rerun_params = vk_client._build_params(rerun_source, "wall.get")
    assert rerun_params["start_time"] == int(rerun_dt.timestamp())
    assert rerun_params["start_time"] > first_start_ts

    # Telegram: first run has watermark=0 and uses _pull_start_date from cli_dates;
    # re-run has watermark>0 so L2 pulls only message IDs > watermark (no re-fetch).
    tg_client = TelegramClient.__new__(TelegramClient)
    tg_first = SimpleNamespace(
        last_item_id=None,
        last_checked=None,
        date_from=None,
        params={"cli_dates": dict(cli_dates)},
    )
    assert tg_client._watermark_id(tg_first) == 0
    assert tg_client._pull_start_date(tg_first).date() == date(2026, 4, 1)

    tg_rerun = SimpleNamespace(
        last_item_id="555",
        last_checked=rerun_dt,
        date_from=None,
        params={
            "telegram_l2_last_item_id": "555",
            "cli_dates": dict(cli_dates),
        },
    )
    assert tg_client._watermark_id(tg_rerun) == 555


def test_req2_ui_removes_legacy_periods_and_uses_since_and_fixed():
    env = _templates()
    wizard_html = env.get_template("web/_task_editor_automation.html").render(
        values={"task_type": "social", "platforms": ["vk"], "window_type": "since", "start_date": "2026-04-01"},
        task_type="social",
        human_fields=False,
        editing_task=SimpleNamespace(id=2, version=4),
        selected_sources=set(),
        timezone_name="Europe/Moscow",
        automation={
            "platforms": {"vk": "ВКонтакте", "telegram": "Telegram", "max": "MAX"},
            "source_types": task_editor.PLATFORM_SOURCE_TYPES,
            "sources": [],
            "scenarios": [],
            "can_digest": False,
            "can_create_scenario": False,
        },
    )
    assert "По настройкам источников" not in wizard_html
    assert "За последние дни" not in wizard_html
    assert 'value="since"' in wizard_html and "Начиная с" in wizard_html
    assert 'data-popover-option="fixed"' in wizard_html and "Между датами" in wizard_html


# ---------------------------------------------------------------------------
# Req 3 & 4 & 5: Custom listbox, collect-only hides setup buttons, direct Save, full Edit form
# ---------------------------------------------------------------------------


def test_req3_req4_req5_custom_listbox_collect_only_direct_save_and_full_edit_form():
    env = _templates()
    # Collect-only social plan (scenario_id == "") counts as configured scenario
    plan_values = {
        "task_type": "social",
        "platform": "vk",
        "platforms": ["vk", "telegram"],
        "source_ids": [10, 20],
        "source_types": ["user", "channel"],
        "queries": "новости",
        "queries_match": "any",
        "city": "Киров",
        "city_id": 66,
        "window_type": "since",
        "start_date": "2026-04-01",
        "end_date": "",
        "scenario_id": "",
        "digest": "no",
        "cron_expr": "0 9 * * *",
        "schedule_timezone": "Europe/Moscow",
    }
    ctx = _base_detail_ctx(
        plan_values=plan_values,
        has_scenario=True,
        scenario_name="Только собрать публикации",
    )
    html = env.get_template("web/task_hub_detail.html").render(**ctx)
    edit_pane = html.split('data-hub-tab-pane="edit"', 1)[1]

    # Req 3: Collect-only hides «Мастер настройки» and «Поручить агенту»
    assert "Мастер настройки" not in edit_pane
    assert "Поручить агенту" not in edit_pane
    assert "Только собрать публикации" in edit_pane
    # Req 3: Scenario picker uses custom listbox (popover_select), NOT native <select name="scenario_id">
    assert 'role="listbox"' in edit_pane
    assert "<select" not in edit_pane.split('id="edit-task-scenario-popover"', 1)[0].split("Сценарий анализа", 1)[1]
    assert 'name="scenario_id" value=""' in edit_pane
    assert 'data-popover-option="5"' in edit_pane

    # Req 5: All fields manually editable on Edit tab
    assert 'name="platforms" value="vk"' in edit_pane
    assert 'name="platforms" value="telegram"' in edit_pane
    assert 'name="platforms" value="max"' in edit_pane
    assert 'name="source_ids" value="10"' in edit_pane
    assert 'name="source_ids" value="20"' in edit_pane
    assert 'name="source_types"' not in edit_pane
    assert 'name="usernames"' in edit_pane
    assert 'name="window_type"' in edit_pane
    assert "Начиная с" in edit_pane and "Между датами" in edit_pane
    assert "По настройкам источников" not in edit_pane
    assert "За последние дни" not in edit_pane
    assert 'name="start_date" value="2026-04-01"' in edit_pane
    assert 'name="queries"' in edit_pane
    assert 'name="city"' in edit_pane
    assert "task-schedule-builder" in edit_pane

    # Req 4: Wizard schedule step has direct Save (intent=publish) and no review step
    wizard_tpl = (ROOT / "app/web/templates/web/_task_editor_automation.html").read_text(encoding="utf-8")
    assert 'data-task-step="review"' not in wizard_tpl
    sched_part = wizard_tpl.split('data-task-step="schedule"', 1)[1]
    assert 'name="intent" value="publish">Сохранить</button>' in sched_part
    assert 'name="intent" value="preview"' not in wizard_tpl


@pytest.mark.asyncio
async def test_req4_prepare_plan_direct_publish_runs_preview_validation_before_publish():
    fake_task = SimpleNamespace(id=2, version=4)
    form = FormData(
        [
            ("task_type", "social"),
            ("platforms", "vk"),
            ("source_ids", "10"),
            ("source_types", "user"),
            ("window_type", "since"),
            ("start_date", "2026-04-01"),
            ("scenario_id", ""),
            ("digest", "no"),
            ("cron_expr", "@once"),
        ]
    )
    fake_sources = [
        {
            "id": 10,
            "name": "Анна Стрижова",
            "platform": "vk",
            "source_type": "user",
            "query_anchor": False,
            "capability": "vk.posts.read",
            "pin": {"kind": "vk_credential", "selection": {"mode": "api"}},
        }
    ]
    publish_mock = AsyncMock(return_value=SimpleNamespace(revision=5, task_version=5))
    configure_mock = AsyncMock()

    # 1. When preview reports not runnable, direct_publish fails closed without publishing
    with (
        patch.object(task_editor.task_service, "action_actor", AsyncMock(return_value=(1, 1, "admin"))),
        patch.object(task_editor, "_sources", AsyncMock(return_value=fake_sources)),
        patch.object(
            task_editor.execution_plan_service,
            "preview",
            AsyncMock(return_value={"runnable": False, "unavailable_reasons": ["resource_unavailable"]}),
        ),
        patch.object(task_editor.execution_plan_service, "publish", publish_mock),
    ):
        with pytest.raises(ExecutionPlanError, match="resource_unavailable"):
            await task_editor.prepare_plan(object(), fake_task, form, direct_publish=True)
        publish_mock.assert_not_awaited()

    # 2. When preview is runnable, direct_publish publishes and configures trigger in one step
    with (
        patch.object(task_editor.task_service, "action_actor", AsyncMock(return_value=(1, 1, "admin"))),
        patch.object(task_editor, "_sources", AsyncMock(return_value=fake_sources)),
        patch.object(
            task_editor.execution_plan_service,
            "preview",
            AsyncMock(return_value={"runnable": True, "scheduled": False, "unavailable_reasons": []}),
        ),
        patch.object(task_editor.execution_plan_service, "publish", publish_mock),
        patch.object(task_editor.task_trigger_service, "configure", configure_mock),
    ):
        res = await task_editor.prepare_plan(object(), fake_task, form, direct_publish=True)
        assert res is None
        publish_mock.assert_awaited_once()
        configure_mock.assert_awaited_once()


# ---------------------------------------------------------------------------
# Req 6 & 7: Draft choice block, save error persistence, agent handoff & chat history
# ---------------------------------------------------------------------------


def test_req6_req7_draft_choice_block_error_display_and_agent_handoff():
    # 1. Draft fields clean_fields preserves platforms & last_error
    fd = FormData(
        [
            ("platforms", "vk"),
            ("platforms", "max"),
            ("source_types", "user"),
            ("window_type", "since"),
            ("start_date", "2026-04-01"),
            ("last_error", "Для платформы MAX пока нет подключённых источников сбора"),
        ]
    )
    cleaned = clean_fields(fd)
    assert cleaned["platforms"] == ["vk", "max"]
    assert cleaned["window_type"] == "since"
    assert "MAX" in cleaned["last_error"]
    assert _form_values(fd)["platforms"] == ["vk", "max"]

    # 2. Chat draft display formats platforms, since period, and save error cleanly
    raw_msg = MARKER + json.dumps(
        {
            "task_id": 2,
            "plan_revision": 0,
            "task": {"title": "Мониторинг Анны", "description": "Посты VK и MAX"},
            "fields": cleaned,
        },
        ensure_ascii=False,
    )
    rendered = web_chat._editor_draft_display(raw_msg)
    assert "Платформы: ВКонтакте, MAX" in rendered
    assert "Период: Начиная с" in rendered
    assert "Ошибка сохранения: Для платформы MAX" in rendered

    # 3. Unfinished draft task renders setup choice block with descriptions, draft error,
    #    and task-scoped agent iframe preserving full conversation history
    env = _templates()
    ctx = _base_detail_ctx(
        plan_values={},
        has_scenario=False,
        editor_draft=cleaned,
    )
    html = env.get_template("web/task_hub_detail.html").render(**ctx)
    assert "data-setup-choice-block" in html
    assert "Мастер настройки" in html
    assert "Поручить агенту" in html
    assert "data-task-draft-notice" in html
    assert "data-task-draft-error" in html
    assert "Для платформы MAX пока нет подключённых источников сбора" in html
    assert 'data-hub-tab-pane="agent"' in html
    assert 'data-src="/web/chat?conversation=task:2&amp;embedded=1"' in html
    assert "data-assist-handoff-prompt=" in html
    assert "Мониторинг Анны Стрижовой" in html
    assert "При сохранении настроек возникла ошибка" in html


@pytest.mark.asyncio
async def test_req7_delegate_response_includes_title_description_and_save_error():
    task = SimpleNamespace(
        id=2,
        version=4,
        title="Мониторинг Анны Стрижовой",
        description="Отслеживать публикации VK и Telegram",
    )
    form = FormData(
        [
            ("platforms", "vk"),
            ("platforms", "telegram"),
            ("last_error", "Выберите хотя бы один источник."),
        ]
    )
    with patch.object(task_compose, "save_draft", AsyncMock()) as save_mock:
        resp = await task_compose.delegate_response(task, form, is_fresh_assist=False)
    save_mock.assert_awaited_once()
    body = json.loads(resp.body.decode("utf-8"))
    assert body["chat_href"] == "/web/chat?conversation=task:2&embedded=1"
    assert "Мониторинг Анны Стрижовой" in body["prompt"]
    assert "Отслеживать публикации VK и Telegram" in body["prompt"]
    assert "Выберите хотя бы один источник." in body["prompt"]


# ---------------------------------------------------------------------------
# Req 8: Multi-platform selection (VK + Telegram + MAX)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_req8_multi_platform_social_plan_and_decode_roundtrip():
    assert set(task_editor.PLATFORMS) == {"vk", "telegram", "max"}
    form = FormData(
        [
            ("platforms", "vk"),
            ("platforms", "telegram"),
            ("source_ids", "10"),
            ("source_ids", "20"),
            ("source_types", "user"),
            ("source_types", "channel"),
            ("window_type", "fixed"),
            ("start_date", "2026-04-01"),
            ("end_date", "2026-04-10"),
            ("scenario_id", "5"),
            ("digest", "no"),
            ("cron_expr", "0 9 * * *"),
            ("schedule_timezone", "Europe/Moscow"),
        ]
    )
    fake_sources = [
        {
            "id": 10,
            "name": "Анна Стрижова",
            "platform": "vk",
            "source_type": "user",
            "query_anchor": False,
            "capability": "vk.posts.read",
            "pin": {"kind": "vk_credential", "selection": {"mode": "api"}},
        },
        {
            "id": 20,
            "name": "Канал новостей TG",
            "platform": "telegram",
            "source_type": "channel",
            "query_anchor": False,
            "capability": "telegram.session.read",
            "pin": {"kind": "grant", "grant_id": 7, "authorization_revision": 1},
        },
    ]
    with patch.object(task_editor, "_sources", AsyncMock(return_value=fake_sources)):
        plan, sources = await task_editor.social_plan(object(), (1, 1, "admin"), form)

    assert len(sources) == 2
    assert [b["capability"] for b in plan["bindings"]] == ["vk.posts.read", "telegram.session.read"]
    assert plan["steps"][0]["parameters"]["window"] == {
        "type": "fixed",
        "start": "2026-04-01",
        "end": "2026-04-10",
    }

    decoded = task_editor._decode_editor_plan(_stored_plan_revision(plan))
    assert decoded["platforms"] == ["vk", "telegram"]
    assert decoded["platform"] == "vk"
    assert decoded["source_ids"] == [10, 20]
    assert decoded["source_types"] == []
    assert decoded["scenario_id"] == 5

    # read_editor_plan derives exact bound source_types for multi-platform VK + Telegram
    with (
        patch.object(
            task_editor.execution_plan_service, "_revision", AsyncMock(return_value=_stored_plan_revision(plan))
        ),
        patch.object(task_editor, "_sources", AsyncMock(return_value=fake_sources)),
        patch.object(task_editor, "_allowed", return_value=True),
        patch("app.services.task_chat._may_view_scenario", return_value=True),
    ):
        decoded_detail, sources = await task_editor.read_editor_plan(
            object(), SimpleNamespace(id=2), identity=(1, 1, "admin"), detail=True
        )
    assert sources == [
        {"name": "Анна Стрижова", "source_type": "user", "source_type_label": "Пользователь"},
        {"name": "Канал новостей TG", "source_type": "channel", "source_type_label": "Канал"},
    ]
    assert decoded_detail["platforms"] == ["vk", "telegram"]
    assert decoded_detail["source_types"] == ["user", "channel"]

    # Selecting MAX (alone or alongside VK) without MAX sources yields max_sources_unavailable
    for max_form in (
        FormData([("platforms", "max"), ("window_type", "since"), ("start_date", "2026-04-01")]),
        FormData([("platforms", "vk"), ("platforms", "max"), ("window_type", "since"), ("start_date", "2026-04-01")]),
        FormData(
            [
                ("platforms", "vk"),
                ("platforms", "max"),
                ("source_ids", "10"),
                ("window_type", "since"),
                ("start_date", "2026-04-01"),
            ]
        ),
    ):
        with (
            patch.object(task_editor, "_sources", AsyncMock(return_value=fake_sources[:1])),
            pytest.raises(ValueError, match="max_sources_unavailable"),
        ):
            await task_editor.social_plan(object(), (1, 1, "admin"), max_form)
    assert "MAX" in _editor_error(ValueError("max_sources_unavailable"))

    # MAX is present in PlatformType enum and canonical PLATFORM_PROVIDERS catalog
    assert PlatformType.get_by_value("max") is PlatformType.MAX
    assert "max" in PLATFORM_PROVIDERS
    assert catalog_platform_config("max")["api_base_url"] == "https://platform-api2.max.ru"


@pytest.mark.asyncio
async def test_req6_req7_delegate_preserves_draft_last_error_and_publish_preserves_task_edits():
    task = SimpleNamespace(
        id=2,
        version=4,
        title="Мониторинг Анны Стрижовой",
        description="Отслеживать публикации VK",
    )
    form = FormData([("platforms", "vk"), ("platforms", "max")])
    with (
        patch.object(task_compose, "read_draft", AsyncMock(return_value={"last_error": "MAX error from save"})),
        patch.object(task_compose, "save_draft", AsyncMock()) as save_mock,
    ):
        resp = await task_compose.delegate_response(task, form, is_fresh_assist=False)
    save_mock.assert_awaited_once_with(
        2,
        4,
        form,
        fresh_assist=False,
        last_error="MAX error from save",
    )
    body = json.loads(resp.body.decode("utf-8"))
    assert "MAX error from save" in body["prompt"]

    # save_existing separates task-field commit from prepare_plan so a publish error
    # does not roll back title/description updates.
    class _Ctx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def begin(self):
            return self

    updated_task = SimpleNamespace(id=2, version=5, title="Новое имя", description="Новое описание")
    publish_form = FormData(
        [
            ("expected_version", "4"),
            ("intent", "publish"),
            ("title", "Новое имя"),
            ("description", "Новое описание"),
            ("platforms", "max"),
        ]
    )
    request = SimpleNamespace(
        form=AsyncMock(return_value=publish_form),
        state=SimpleNamespace(tenant=None),
        query_params={},
        app=SimpleNamespace(state=SimpleNamespace(csrf_manager=None)),
    )
    session_calls = {"count": 0}

    def _session_maker():
        session_calls["count"] += 1
        return _Ctx()

    with (
        patch("app.web.task_surface._form_checked"),
        patch.object(task_compose, "async_session_maker", _session_maker),
        patch.object(task_compose.task_service, "get", AsyncMock(return_value=task)),
        patch.object(task_compose, "_apply_task_updates", AsyncMock(return_value=updated_task)) as apply_mock,
        patch.object(task_editor, "load_editor_task", AsyncMock(return_value=(task, {}))),
        patch.object(task_editor, "prepare_plan", AsyncMock(side_effect=ExecutionPlanError("max_sources_unavailable"))),
        pytest.raises(ExecutionPlanError, match="max_sources_unavailable"),
    ):
        await task_compose.save_existing(request, 2)
    assert session_calls["count"] == 2
    apply_mock.assert_awaited_once()


def test_js_wizard_update_choices_and_dialog_per_frame_handoff():
    node = shutil.which("node")
    if not node:
        pytest.skip("node binary unavailable")
    editor_js = str(ROOT / "app/static/js/task-editor.js")
    dialog_js = str(ROOT / "app/static/js/task-editor-dialog.js")
    script = f"""
const fs = require("fs");
const vm = require("vm");

function makeEl(tag, attrs = {{}}) {{
  const el = {{
    tagName: tag.toUpperCase(),
    attributes: {{ ...attrs }},
    dataset: {{}},
    hidden: false,
    disabled: false,
    checked: Boolean(attrs.checked),
    value: attrs.value || "",
    textContent: "",
    innerHTML: "",
    children: [],
    parent: null,
    listeners: {{}},
    classList: {{ toggle() {{}}, add() {{}}, remove() {{}} }},
    addEventListener(ev, fn) {{ (this.listeners[ev] ||= []).push(fn); }},
    dispatchEvent(ev) {{
      for (const fn of this.listeners[ev.type] || []) fn(ev);
      return true;
    }},
    getAttribute(name) {{ return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }},
    setAttribute(name, val) {{
      this.attributes[name] = String(val);
      if (name === "hidden") this.hidden = true;
    }},
    removeAttribute(name) {{
      delete this.attributes[name];
      if (name === "hidden") this.hidden = false;
    }},
    hasAttribute(name) {{ return Object.prototype.hasOwnProperty.call(this.attributes, name); }},
    querySelector(sel) {{ return el.querySelectorAll(sel)[0] || null; }},
    querySelectorAll(sel) {{
      const out = [];
      const walk = (node) => {{
        for (const c of node.children || []) {{
          if (matches(c, sel)) out.push(c);
          walk(c);
        }}
      }};
      walk(this);
      return out;
    }},
    closest(sel) {{
      let cur = this;
      while (cur) {{
        if (matches(cur, sel)) return cur;
        cur = cur.parent;
      }}
      return null;
    }},
    focus() {{}},
    setCustomValidity() {{}},
    reportValidity() {{ return true; }},
    appendChild(child) {{ child.parent = this; this.children.push(child); return child; }},
    append(...items) {{ for (const c of items) this.appendChild(c); }},
    replaceChildren(...items) {{ this.children = []; for (const c of items) this.appendChild(c); }},
    toggleAttribute(name, force) {{
      const on = force === undefined ? !this.hasAttribute(name) : Boolean(force);
      if (on) this.setAttribute(name, "");
      else this.removeAttribute(name);
    }},
  }};
  for (const [k, v] of Object.entries(attrs)) {{
    if (k.startsWith("data-")) {{
      const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      el.dataset[camel] = v;
    }}
  }}
  return el;
}}

function matches(el, sel) {{
  for (const part of sel.split(",").map((s) => s.trim())) {{
    if (part === 'input[name="platforms"]:checked:enabled') {{
      if (el.tagName === "INPUT" && el.attributes.name === "platforms" && el.checked) return true;
      continue;
    }}
    if (part === 'input[name="platforms"]') {{
      if (el.tagName === "INPUT" && el.attributes.name === "platforms") return true;
      continue;
    }}
    if (part === 'input[name="platform"]:checked') {{
      if (el.tagName === "INPUT" && el.attributes.name === "platform" && el.checked) return true;
      continue;
    }}
    if (part.startsWith(".")) {{
      if ((el.attributes.class || "").split(/\\s+/).includes(part.slice(1))) return true;
      continue;
    }}
    if (part.startsWith("[") && part.endsWith("]")) {{
      const inner = part.slice(1, -1);
      const eqIdx = inner.indexOf("=");
      if (eqIdx === -1) {{
        if (el.hasAttribute(inner)) return true;
      }} else {{
        const attr = inner.slice(0, eqIdx);
        const val = inner.slice(eqIdx + 1).replace(/^["']|["']$/g, "");
        if (el.getAttribute(attr) === val) return true;
      }}
    }} else if (part.includes("[")) {{
      const tag = part.slice(0, part.indexOf("[")).toUpperCase();
      const attrPart = part.slice(part.indexOf("["));
      if (el.tagName === tag && matches(el, attrPart)) return true;
    }} else if (/^[a-z]+$/i.test(part)) {{
      if (el.tagName === part.toUpperCase()) return true;
    }}
  }}
  return false;
}}

const form = makeEl("form", {{ "data-task-editor": "", "data-initial-step": "main" }});
const controls = makeEl("div", {{ "data-task-step-controls": "", hidden: "" }});
controls.hidden = true;
const summary = makeEl("p", {{ "data-task-summary": "" }});
const stepper = makeEl("ol", {{ "data-wizard-stepper": "", hidden: "" }});
stepper.hidden = true;
const stepSources = makeEl("div", {{ "data-task-step": "sources", hidden: "" }});
const stepPeriod = makeEl("div", {{ "data-task-step": "period", hidden: "" }});
const stepSchedule = makeEl("div", {{ "data-task-step": "schedule", hidden: "" }});
const stepMain = makeEl("div", {{ "data-task-step": "main" }});
const sourcesHeading = makeEl("h2", {{ "data-sources-heading": "" }});
const pVk = makeEl("input", {{ name: "platforms", value: "vk", checked: true }});
const pTg = makeEl("input", {{ name: "platforms", value: "telegram" }});
const pMax = makeEl("input", {{ name: "platforms", value: "max" }});
const taskType = makeEl("input", {{ name: "task_type", value: "social" }});
const windowType = makeEl("input", {{ name: "window_type", value: "since" }});
const endField = makeEl("div", {{ "data-window-end-field": "" }});
const endInput = makeEl("input", {{ name: "end_date" }});
endField.appendChild(endInput);
const scenarioId = makeEl("input", {{ name: "scenario_id", value: "" }});
const digest = makeEl("select", {{ name: "digest", value: "no" }});
const digestNote = makeEl("p", {{ "data-digest-note": "" }});
const scheduleFields = makeEl("div", {{ "data-schedule-fields": "" }});
const saveBtn = makeEl("button", {{ "data-task-save": "", value: "save" }});
const nextBtn = makeEl("button", {{ "data-task-go": "sources", "data-task-next": "" }});
for (const c of [controls, summary, stepper, stepMain, stepSources, stepPeriod, stepSchedule, sourcesHeading, pVk, pTg, pMax, taskType, windowType, endField, scenarioId, digest, digestNote, scheduleFields, saveBtn]) {{
  form.appendChild(c);
}}
stepMain.appendChild(nextBtn);
form.elements = [taskType, windowType, scenarioId, digest, pVk, pTg, pMax];
form.elements.namedItem = (name) => ({{ task_type: taskType, window_type: windowType, scenario_id: scenarioId, digest }}[name] || null);

const docListeners = {{}};
const documentMock = {{
  activeElement: null,
  body: {{ dataset: {{}} }},
  createElement(tag) {{ return makeEl(tag); }},
  addEventListener(ev, fn) {{ (docListeners[ev] ||= []).push(fn); }},
  querySelector(sel) {{ return sel === "[data-task-editor]" ? form : null; }},
  querySelectorAll(sel) {{ return sel === "[data-task-editor]" ? [form] : []; }},
}};

const ctx = {{
  Event,
  document: documentMock,
  window: {{ addEventListener() {{}}, location: {{ origin: "http://localhost", search: "" }}, self: null, top: null }},
  URL,
  URLSearchParams,
  Set,
  Array,
  Boolean,
  fetch: () => Promise.resolve({{ ok: true, json: async () => ({{}}) }}),
  setTimeout,
  clearTimeout,
}};
ctx.window.self = ctx.window;
ctx.window.top = ctx.window;

vm.runInNewContext(fs.readFileSync({json.dumps(editor_js)}, "utf8"), ctx);
for (const fn of docListeners.DOMContentLoaded || []) fn();

if (sourcesHeading.textContent !== "Источники и поиск ВКонтакте") {{
  throw new Error("Unexpected VK heading: " + sourcesHeading.textContent);
}}
if (!endField.hidden || !endInput.disabled) {{
  throw new Error("end_date must be hidden and disabled for since");
}}
windowType.value = "fixed";
form.dispatchEvent({{ type: "change", target: windowType }});
if (endField.hidden || endInput.disabled) {{
  throw new Error("end_date must be visible and enabled for fixed");
}}
pTg.checked = true;
form.dispatchEvent({{ type: "change", target: pTg }});
if (sourcesHeading.textContent !== "Источники выбранных платформ") {{
  throw new Error("Unexpected multi-platform heading: " + sourcesHeading.textContent);
}}
pVk.checked = false;
pTg.checked = false;
pMax.checked = true;
form.dispatchEvent({{ type: "change", target: pMax }});
if (sourcesHeading.textContent !== "Источники MAX") {{
  throw new Error("Unexpected MAX heading: " + sourcesHeading.textContent);
}}
form.dispatchEvent({{ type: "click", target: nextBtn }});
if (stepper.hidden) {{
  throw new Error("Stepper should be un-hidden on sources step");
}}
const dialogSrc = fs.readFileSync({json.dumps(dialog_js)}, "utf8");
if (dialogSrc.includes("let assistPromptSent")) {{
  throw new Error("assistPromptSent must be per-frame, not module-level");
}}
if (!dialogSrc.includes("agentFrame.dataset.assistPromptSent")) {{
  throw new Error("Expected agentFrame.dataset.assistPromptSent");
}}
console.log("JS_OK");
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node check failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    assert "JS_OK" in proc.stdout


@pytest.mark.asyncio
async def test_search_scope_and_phrases_roundtrip_without_persisting_query_on_source(monkeypatch):
    from app.services.collection.intent import platform_collection
    from app.services.task_execution_plans import _step_vk_required_methods
    from app.types import SourceType

    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[SimpleNamespace(id=11), None, SimpleNamespace(id=12), None])
    )
    create = AsyncMock(return_value=SimpleNamespace(id=81))
    grant = {"owner_user_id": 7, "grant_id": 13, "authorization_revision": 3}
    tg = AsyncMock(
        return_value=SimpleNamespace(
            id=82,
            owner_user_id=7,
            owner_task_id=None,
            owner_card_id=None,
            lane_private=False,
            is_active=True,
            params={
                "mode": "user",
                "token_owner": 7,
                "telegram_authorization": {"grant_id": 13, "authorization_revision": 3},
            },
        )
    )
    monkeypatch.setattr(task_editor, "_allowed", lambda *_args: True)
    monkeypatch.setattr(task_editor, "_active_actor_telegram_grant", AsyncMock(return_value=grant))
    monkeypatch.setattr(task_editor.Source.objects, "create", create)
    monkeypatch.setattr(task_editor, "create_telegram_for_actor", tg)
    vk = dict(
        id=81,
        platform="vk",
        query_anchor=True,
        capability="vk.posts.read",
        pin={"kind": "vk_credential", "selection": {"mode": "user", "credential_id": 5}},
    )
    telegram = dict(
        id=82,
        platform="telegram",
        query_anchor=True,
        capability="telegram.session.read",
        pin={"kind": "grant", "grant_id": 13, "authorization_revision": 3},
    )
    monkeypatch.setattr(task_editor, "_sources", AsyncMock(side_effect=[[vk], [telegram]]))
    fields = [("platforms", "vk"), ("platforms", "telegram"), ("queries", "Киров\nремонт"), ("queries_match", "all")]
    plan, _ = await task_editor.social_plan(session, (4, 7, "owner"), FormData(fields), task_id=91)
    for call, expected in ((create, "discovery:7:91"), (tg, "discovery:7:91:13:3")):
        record = call.await_args.kwargs
        assert record["source_type"] is SourceType.SEARCH and record["external_id"] == expected
        assert "Киров" not in str(record) and "query" not in record.get("params", {})
        assert record["session"] is session and record["tenant_id"] == 4
    assert tg.await_args.kwargs["grant"] == grant
    params = plan["steps"][0]["parameters"]
    assert params["search_platforms"] == ["vk", "telegram"]
    assert params["collection"]["discovery"]["queries"] == []
    assert "users.search" in _step_vk_required_methods(SimpleNamespace(parameters=params))
    decoded = task_editor._decode_editor_plan(_stored_plan_revision(plan))
    assert decoded["source_ids"] == [] and decoded["queries"] == "Киров\nремонт"
    for provider in ("vk", "telegram"):
        assert platform_collection(params, provider)["discovery"]["queries_match"] == "all"
        assert platform_collection(params, provider)["discovery"]["queries"] == ["Киров", "ремонт"]
