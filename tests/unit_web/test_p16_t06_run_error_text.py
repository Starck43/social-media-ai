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


def test_analysis_phase_reports_covered_of_received_with_reason():
    from app.web.task_progress import canonical_run_progress

    view = canonical_run_progress(
        _run(
            status="done",
            steps={
                "collect": {"status": "done", "count": 5},
                "analyze": {
                    "status": "done",
                    "count": 1,
                    "sources": [{"source_id": 2939, "received": 5, "covered": 4, "reason": "media_uncovered"}],
                },
            },
        )
    )
    collect, analyze = view["phases"]
    assert "received" not in collect and "covered" not in collect
    assert analyze["received"] == 5
    assert analyze["covered"] == 4
    assert analyze["reason_text"] == "не все вложения проанализированы"


def test_phase_macro_uses_honest_received_and_covered_labels():
    from app.web.task_progress import canonical_run_progress

    view = canonical_run_progress(
        _run(
            status="done",
            steps={
                "collect": {"status": "done", "count": 5},
                "analyze": {
                    "status": "done",
                    "count": 1,
                    "sources": [{"source_id": 2939, "received": 5, "covered": 4, "reason": "media_uncovered"}],
                },
            },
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
    assert "Получено записей: 5" in html
    assert "Обработано записей: 4 из 5" in html
    assert "не все вложения проанализированы" in html


def test_collection_phase_reports_newly_collected_vs_returned():
    from app.web.task_progress import canonical_run_progress

    view = canonical_run_progress(
        _run(
            status="done",
            steps={
                "collect": {
                    "status": "done",
                    "count": 5,
                    "sources": [{"source_id": 2939, "new_items": 0}, {"source_id": 2940, "new_items": 2}],
                },
                "analyze": {"status": "done", "count": 1},
            },
        )
    )
    collect = view["phases"][0]
    assert collect["processed"] == 5
    assert collect["new_received"] == 2


def test_phase_macro_shows_new_count_and_analysis_failure_phrase():
    from app.web.task_progress import _step_error_note, canonical_run_progress

    assert _step_error_note("analysis_unavailable") == "Ошибка: анализ не выполнен"
    view = canonical_run_progress(
        _run(
            status="failed",
            steps={
                "collect": {"status": "done", "count": 5, "sources": [{"source_id": 2939, "new_items": 0}]},
                "analyze": {"status": "unavailable", "error": "analysis_unavailable"},
            },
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
    assert "Получено записей: 5 (новых: 0)" in html
    assert "Ошибка: анализ не выполнен" in html


def test_browser_history_refreshes_after_modal_admission_event():
    """A run launched from the modal re-arms history polling via the event."""
    from playwright.sync_api import sync_playwright

    from app.web.task_progress import canonical_run_progress
    from tests.unit_web.test_p22_t40_task_ux_and_today_connections import _templates
    from tests.unit_web.test_p22_t41_task_edit_ux import _detail_ctx

    ctx = _detail_ctx()
    ctx["receipts"] = [canonical_run_progress(_run(status="cancelled"))]
    template = _templates()
    html = template.get_template("web/task_hub_detail.html").render(**ctx)
    done = canonical_run_progress(
        _run("done", {"collect": {"status": "done", "count": 1}, "analyze": {"status": "done", "count": 0}})
    )
    final_html = template.get_template("web/_task_run_history.html").render(receipts=[done])
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chromium")
        page = browser.new_page(viewport={"width": 1280, "height": 900})

        def route(request):
            path = request.request.url.split("http://task.test", 1)[-1].split("?", 1)[0]
            if path.endswith("/run-history"):
                request.fulfill(status=200, content_type="text/html", body=final_html)
            elif path.startswith("/static/"):
                from pathlib import Path as _Path

                static = _Path(__file__).resolve().parents[2] / "app" / "static"
                asset = static / path[len("/static/") :]
                request.fulfill(status=200, path=str(asset)) if asset.is_file() else request.fulfill(status=404)
            elif path.startswith("/web/tasks/"):
                request.fulfill(status=200, content_type="text/html", body=html)
            else:
                request.fulfill(status=200, body="")

        page.route("http://task.test/**", route)
        page.goto("http://task.test/web/tasks/9")
        history = page.locator("[data-task-run-history]")
        assert "Отменён" in history.inner_text()
        page.evaluate(
            "() => window.dispatchEvent(new CustomEvent('task-run-admitted', {detail: {taskUrl: '/web/tasks/9'}}))"
        )
        page.wait_for_function(
            "document.querySelector('[data-task-run-history] [data-run-state=\"done\"]') !== null",
            timeout=15000,
        )
        assert "Выполнено" in history.inner_text()
        page.close()
        browser.close()


def test_bounded_step_error_never_persists_free_text():
    from app.services.social.vk_connections import VKConnectionDenied
    from app.services.task_run_worker import _bounded_step_error

    assert _bounded_step_error(VKConnectionDenied("vk_access_connection_expired")) == (
        "vk_access_connection_expired"
    )
    assert _bounded_step_error(RuntimeError("db password hunter2 at host")) == "runtime_error"
    assert _bounded_step_error(PermissionError("denied by policy")) == "permission_error"
