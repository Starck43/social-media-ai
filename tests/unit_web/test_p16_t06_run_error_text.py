"""P16-T06 (owner-requested): a failed run phase shows the brief true cause
instead of a bare "Ошибка"; only bounded static codes are persisted."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, select_autoescape

ROOT = Path(__file__).resolve().parents[2]


def _run(status="failed", steps=None, code=None):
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
        result={"steps": steps or {}, **({"code": code} if code else {})},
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
    assert "личный аккаунт VK" in _step_error_note("population_auth_required")


def test_admission_refused_for_personal_search_shows_connect_note():
    from app.web.task_progress import canonical_run_progress

    view = canonical_run_progress(_run(code="population_auth_required"))
    collect, analyze = view["phases"]
    assert "личный аккаунт VK" in collect["note"]
    assert collect["state"] == "failed"
    assert analyze["note"] == "Не выполнялся"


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
            [
                DictLoader({"base.html": "{% block content %}{% endblock %}"}),
                FileSystemLoader(ROOT / "app/web/templates"),
            ],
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
            [
                DictLoader({"base.html": "{% block content %}{% endblock %}"}),
                FileSystemLoader(ROOT / "app/web/templates"),
            ],
        ),
        autoescape=select_autoescape(("html",)),
    )
    html = env.from_string(
        '{% from "web/_run_progress.html" import canonical_phases %}{{ canonical_phases(phases) }}'
    ).render(phases=view["phases"])
    assert "Получено записей: 5" in html
    assert "Обработано записей: 4 из 5" in html
    assert "не все вложения проанализированы" in html


def test_analysis_phase_explains_already_analyzed_only_with_reason():
    from app.web.task_progress import canonical_run_progress

    env = Environment(
        loader=ChoiceLoader(
            [
                DictLoader({"base.html": "{% block content %}{% endblock %}"}),
                FileSystemLoader(ROOT / "app/web/templates"),
            ],
        ),
        autoescape=select_autoescape(("html",)),
    )
    tpl = env.from_string('{% from "web/_run_progress.html" import canonical_phases %}{{ canonical_phases(phases) }}')

    dedup_view = canonical_run_progress(
        _run(
            status="done",
            steps={
                "collect": {"status": "done", "count": 55, "sources": [{"source_id": 3190, "staged_items": 0}]},
                "analyze": {
                    "status": "done",
                    "count": 0,
                    "sources": [{"source_id": 3190, "received": 55, "covered": 0, "reason": "already_analyzed"}],
                },
            },
        )
    )
    _, analyze = dedup_view["phases"]
    assert analyze["reason_text"] == "все записи уже проанализированы ранее — новых результатов нет"
    dedup_html = tpl.render(phases=dedup_view["phases"])
    assert "Обработано записей: 0 из 55" in dedup_html
    assert "все записи уже проанализированы ранее — новых результатов нет" in dedup_html

    plain_view = canonical_run_progress(
        _run(
            status="done",
            steps={
                "collect": {"status": "done", "count": 55},
                "analyze": {
                    "status": "done",
                    "count": 0,
                    "sources": [{"source_id": 3190, "received": 55, "covered": 0, "reason": None}],
                },
            },
        )
    )
    _, plain_analyze = plain_view["phases"]
    assert "reason_text" not in plain_analyze
    assert "уже проанализированы" not in tpl.render(phases=plain_view["phases"])


@pytest.mark.asyncio
async def test_analyze_posts_marks_already_analyzed_only_when_all_hashes_covered(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services import task_run_social
    from app.services.ai import analyzer as analyzer_mod

    rows = [
        SimpleNamespace(id=1, source_id=3190, content_hash="h1", as_agent_item=lambda: {"content_hash": "h1"}),
        SimpleNamespace(id=2, source_id=3190, content_hash="h2", as_agent_item=lambda: {"content_hash": "h2"}),
    ]

    class FakeSession:
        async def scalar(self, *_a, **_k):
            return SimpleNamespace(id=3190, tenant_id=1)

        async def scalars(self, *_a, **_k):
            return rows

    class FakeParams:
        targets = {}

    monkeypatch.setattr(task_run_social, "pinned_scenario", lambda *_a: SimpleNamespace(id=10))
    monkeypatch.setattr(task_run_social, "_retire_task_staged", AsyncMock(return_value=0))
    monkeypatch.setattr(task_run_social, "_record_uncovered_attempts", AsyncMock(return_value=0))
    monkeypatch.setattr("app.services.task_parameters.parse_step_parameters", lambda *_a: FakeParams())

    state = {"completed": {"h1", "h2"}}

    class FakeAnalyzer:
        def __init__(self):
            self.reported_errors = 0
            self.completed_hashes = set()
            self.current_fingerprint = "fp"

        async def analyze_content(self, *_a, **_k):
            self.completed_hashes = set(state["completed"])
            return []

    monkeypatch.setattr(analyzer_mod, "AIAnalyzer", FakeAnalyzer)
    resource = SimpleNamespace(selection=SimpleNamespace(resource_id=3190))
    context = SimpleNamespace(tenant_id=1, job_id=100, principal_id=2)
    step = SimpleNamespace(operation="social.analyze", parameters={}, scenario_id=10)

    out_dedup = await task_run_social.analyze_posts(
        FakeSession(), context, step, {"posts": [[[3190, 1], [3190, 2]]]}, (resource,)
    )
    assert out_dedup.coverage == ({"source_id": 3190, "received": 2, "covered": 0, "reason": "already_analyzed"},)

    state["completed"] = {"h1"}
    out_partial = await task_run_social.analyze_posts(
        FakeSession(), context, step, {"posts": [[[3190, 1], [3190, 2]]]}, (resource,)
    )
    assert out_partial.coverage == ({"source_id": 3190, "received": 2, "covered": 0, "reason": None},)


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

    assert _bounded_step_error(VKConnectionDenied("vk_access_connection_expired")) == ("vk_access_connection_expired")
    assert _bounded_step_error(RuntimeError("db password hunter2 at host")) == "runtime_error"
    assert _bounded_step_error(PermissionError("denied by policy")) == "permission_error"
