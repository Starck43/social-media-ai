"""P22-T53: bounded launch outcomes and the terminal run notification."""

from __future__ import annotations

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.jobs import dispatcher
from app.services.task_run_outcomes import notification_summary, run_outcome

__source_only__ = True


def _run(status, result=None):
    return NS(status=status, result=result or {})


def test_finished_run_reports_bounded_counts():
    outcome = run_outcome(
        _run(
            "done",
            {
                "steps": {
                    "collect": {"status": "done", "count": 12},
                    "analyze": {"status": "done", "count": 3},
                },
                "coverage": "complete",
                "artifacts": {"collect": [{"kind": "collected", "id": 1, "source_ids": [7]}]},
            },
        )
    )

    assert outcome["tone"] == "ok" and outcome["title"] == "Выполнено"
    assert {"label": "Обработано записей", "value": 15} in outcome["counts"]


def test_partial_coverage_is_a_warning_not_success():
    outcome = run_outcome(_run("done", {"coverage": "partial", "steps": {}}))

    assert outcome["tone"] == "warning" and outcome["title"] == "Выполнено частично"


def test_refusal_code_keeps_its_fixed_explanation():
    outcome = run_outcome(_run("failed", {"code": "reauth_required"}))

    assert outcome["tone"] == "error"
    assert outcome["title"] == "Нужно заново подключить доступ к источнику"
    assert "авторизация истекла" in outcome["hint"].lower() or "авторизация истекла" in outcome["hint"]
    assert outcome["auth_url"] == "/web/settings?tab=connections" and outcome["auth_label"]


def test_live_outcome_renders_the_authorization_link():
    from pathlib import Path

    from jinja2 import Environment, FileSystemLoader

    templates = Path(__file__).resolve().parents[2] / "app/web/templates"
    env = Environment(loader=FileSystemLoader(templates), autoescape=True)
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    html = env.get_template("web/_task_run_live.html").render(
        receipt={
            "run_id": 9,
            "status": "failed",
            "status_label": "Ошибка",
            "effective_at": None,
            "waiting_reason": "",
            "phases": [],
            "live": False,
        },
        outcome=run_outcome(_run("failed", {"code": "reauth_required"})),
    )

    assert 'href="/web/settings?tab=connections"' in html
    assert "Обновить подключение" in html


def test_skipped_and_superseded_runs_are_quiet_facts():
    skipped = run_outcome(_run("skipped", {"reason": "active_run"}))
    superseded = run_outcome(_run("cancelled", {"reason": "superseded"}))

    assert skipped["tone"] == "quiet" and "ещё выполняется" in skipped["message"]
    assert superseded["tone"] == "quiet" and "новым" in superseded["message"]


def test_notification_summary_names_the_task_and_status():
    title, message, tone = notification_summary("Собрать сводку", _run("failed", {"code": "reauth_required"}))

    assert title == "Задача «Собрать сводку»: Нужно заново подключить доступ к источнику"
    assert "подключение источника" in message.lower()
    assert tone == "error"


def test_notification_summary_includes_bounded_counters():
    title, message, tone = notification_summary(
        "Task", _run("done", {"steps": {"collect": {"status": "done", "count": 12}}})
    )
    assert "Шагов выполнено: 1" in message
    assert "Обработано записей: 12" in message
    assert tone == "ok"


class _Session:
    def __init__(self, results):
        self.results = list(results)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def scalar(self, _query):
        return self.results.pop(0) if self.results else None


@pytest.mark.asyncio
async def test_terminal_canonical_run_creates_one_bounded_notification(monkeypatch):
    job = NS(id=5, task_run_id=9, tenant_id=1)
    run = NS(id=9, task_id=2, status="failed", result={"code": "reauth_required"})
    task = NS(id=2, title_encrypted="Собрать сводку")
    monkeypatch.setattr("app.core.database.async_session_maker", lambda: _Session([job, run, task]))
    create = AsyncMock()
    monkeypatch.setattr("app.services.notifications.service.notify.create", create)

    await dispatcher._notify_canonical_run(NS(job_id=5, tenant_id=1, initiated_by_user_id=8))

    create.assert_awaited_once()
    kwargs = create.await_args.kwargs
    assert kwargs["dedup_key"] == "task-run:9:outcome"
    assert kwargs["recipient_user_ids"] == [8]
    assert kwargs["severity"] == "action_required"
    assert "Собрать сводку" in kwargs["title"]


@pytest.mark.asyncio
async def test_live_canonical_run_does_not_notify(monkeypatch):
    job = NS(id=5, task_run_id=9, tenant_id=1)
    run = NS(id=9, task_id=2, status="running", result={})
    monkeypatch.setattr("app.core.database.async_session_maker", lambda: _Session([job, run]))
    create = AsyncMock()
    monkeypatch.setattr("app.services.notifications.service.notify.create", create)

    await dispatcher._notify_canonical_run(NS(job_id=5, tenant_id=1, initiated_by_user_id=8))

    create.assert_not_awaited()
