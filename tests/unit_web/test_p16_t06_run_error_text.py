"""P16-T06 (owner-requested): a failed run phase shows the brief true cause
instead of a bare "Ошибка"; only bounded static codes are persisted."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS

from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, select_autoescape

ROOT = Path(__file__).resolve().parents[2]


def _run(status="failed", steps=None):
    from app.core.pii import encrypt_pii

    return NS(
        id=9,
        status=status,
        effective_at=datetime(2026, 12, 8, 22, 54, tzinfo=timezone.utc),
        trigger_id=None,
        admitted_inputs_encrypted=encrypt_pii(
            json.dumps(
                {
                    "plan": {
                        "steps": [
                            {"name": "collect", "operation": "social.collect"},
                            {"name": "analyze", "operation": "social.analyze", "scenario_id": 10},
                        ]
                    }
                }
            )
        ),
        result={"steps": steps or {}},
    )


def test_failed_collection_phase_shows_brief_true_cause():
    from app.web.task_progress import canonical_run_progress

    view = canonical_run_progress(
        _run(
            steps={
                "collect": {
                    "status": "unavailable",
                    "error": "social_collection_unavailable:vk_selected_authorization_error",
                }
            }
        )
    )
    collect, analyze = view["phases"]
    assert collect["note"] == "Ошибка: VK отклонил личный токен"
    assert collect["error"] == "social_collection_unavailable:vk_selected_authorization_error"
    assert analyze["note"] == "Не выполнялся"


def test_expired_and_unknown_causes_are_named_briefly():
    from app.web.task_progress import _step_error_note

    assert _step_error_note("social_collection_unavailable:vk_access_connection_expired") == (
        "Ошибка: VK-токен истёк, нужно переподключить"
    )
    assert _step_error_note("upstream_unavailable") == "Ошибка: нет данных предыдущего этапа"
    assert _step_error_note("mystery_code") == "Ошибка: mystery_code"


def test_completed_phase_keeps_its_note():
    from app.web.task_progress import canonical_run_progress

    view = canonical_run_progress(
        _run(
            status="done",
            steps={
                "collect": {"status": "done", "count": 3},
                "analyze": {"status": "done", "count": 2},
            },
        )
    )
    assert [phase["note"] for phase in view["phases"]] == ["Этап завершён", "Этап завершён"]
    assert all("error" not in phase for phase in view["phases"])


def test_phase_macro_renders_the_error_text():
    from app.web.task_progress import canonical_run_progress

    view = canonical_run_progress(
        _run(
            steps={
                "collect": {
                    "status": "unavailable",
                    "error": "social_collection_unavailable:vk_selected_authorization_error",
                }
            }
        )
    )
    env = Environment(
        loader=ChoiceLoader(
            [DictLoader({"base.html": "{% block content %}{% endblock %}"}), FileSystemLoader(ROOT / "app/web/templates")],
        ),
        autoescape=select_autoescape(("html",)),
    )
    html = env.from_string(
        '{% from "web/_run_progress.html" import canonical_phases %}{{ canonical_phases(phases) }}'
    ).render(phases=view["phases"])
    assert "Ошибка: VK отклонил личный токен" in html
    assert "Сбор данных" in html


def test_bounded_step_error_never_persists_free_text():
    from app.services.social.vk_connections import VKConnectionDenied
    from app.services.task_run_worker import _bounded_step_error

    assert _bounded_step_error(VKConnectionDenied("vk_access_connection_expired")) == (
        "vk_access_connection_expired"
    )
    assert _bounded_step_error(RuntimeError("db password hunter2 at host")) == "runtime_error"
    assert _bounded_step_error(PermissionError("denied by policy")) == "permission_error"
