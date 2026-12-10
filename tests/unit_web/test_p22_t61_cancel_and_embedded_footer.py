"""Focused unit tests for run cancellation, combined footer progress, and history stop controls."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from jinja2 import Environment, FileSystemLoader

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def test_combined_run_progress_two_stage_and_one_stage():
    from app.web.task_progress import combined_run_progress

    # 2-stage: pending -> 0%
    p0 = combined_run_progress(
        {
            "status": "pending",
            "status_label": "В очереди",
            "live": True,
            "waiting_reason": "Запуск в очереди",
            "phases": [
                {"key": "collection", "label": "Сбор данных", "state": "pending", "percent": None},
                {"key": "analysis", "label": "Анализ полученных данных", "state": "pending", "percent": None},
            ],
        }
    )
    assert p0["stages"] == 2
    assert p0["percent"] == 0
    assert "Сбор и анализ" in p0["title"]

    # 2-stage: collection running at 40% -> 20%
    p1 = combined_run_progress(
        {
            "status": "running",
            "status_label": "Выполняется",
            "live": True,
            "phases": [
                {
                    "key": "collection",
                    "label": "Сбор данных",
                    "state": "running",
                    "percent": 40,
                    "processed": 4,
                    "total": 10,
                },
                {"key": "analysis", "label": "Анализ полученных данных", "state": "pending", "percent": None},
            ],
        }
    )
    assert p1["stages"] == 2
    assert p1["percent"] == 20
    assert "Этап 1/2" in p1["title"]

    # 2-stage: collection done, analysis running unknown % -> 50%
    p2a = combined_run_progress(
        {
            "status": "running",
            "status_label": "Выполняется",
            "live": True,
            "phases": [
                {"key": "collection", "label": "Сбор данных", "state": "done", "percent": 100, "processed": 5},
                {"key": "analysis", "label": "Анализ полученных данных", "state": "running", "percent": None},
            ],
        }
    )
    assert p2a["percent"] == 50
    assert "Этап 2/2" in p2a["title"]

    # 2-stage: collection done, analysis at 60% -> 80%
    p2b = combined_run_progress(
        {
            "status": "running",
            "status_label": "Выполняется",
            "live": True,
            "phases": [
                {"key": "collection", "label": "Сбор данных", "state": "done", "percent": 100, "processed": 5},
                {
                    "key": "analysis",
                    "label": "Анализ полученных данных",
                    "state": "running",
                    "percent": 60,
                    "processed": 3,
                    "total": 5,
                },
            ],
        }
    )
    assert p2b["percent"] == 80
    assert "3 из 5" in p2b["detail"]

    # 2-stage: done partial & cancelled
    p_partial = combined_run_progress(
        {
            "status": "done",
            "status_label": "Выполнено частично",
            "live": False,
            "phases": [
                {"key": "collection", "label": "Сбор данных", "state": "done", "percent": 100, "processed": 5},
                {
                    "key": "analysis",
                    "label": "Анализ полученных данных",
                    "state": "done",
                    "percent": 100,
                    "processed": 1,
                },
            ],
        }
    )
    assert p_partial["state"] == "partial"
    assert p_partial["percent"] == 100

    p_cancel = combined_run_progress(
        {
            "status": "cancelled",
            "status_label": "Отменён",
            "live": False,
            "phases": [
                {"key": "collection", "label": "Сбор данных", "state": "done", "percent": 100, "processed": 5},
                {"key": "analysis", "label": "Анализ полученных данных", "state": "cancelled", "percent": 20},
            ],
        }
    )
    assert p_cancel["percent"] == 60
    assert p_cancel["title"] == "Работа остановлена"

    # 1-stage: collect-only
    c1 = combined_run_progress(
        {
            "status": "running",
            "status_label": "Выполняется",
            "live": True,
            "phases": [
                {
                    "key": "collection",
                    "label": "Сбор данных",
                    "state": "running",
                    "percent": 40,
                    "processed": 8,
                    "total": 20,
                },
            ],
        }
    )
    assert c1["stages"] == 1
    assert c1["percent"] == 40
    assert c1["title"] == "Сбор данных"


class _FakeSession:
    def __init__(self, scalar_values):
        self._scalar_values = list(scalar_values)
        self.flushed = False

    async def scalar(self, *_args, **_kwargs):
        return self._scalar_values.pop(0) if self._scalar_values else None

    async def flush(self):
        self.flushed = True


@pytest.mark.asyncio
async def test_cancel_run_updates_running_and_pending_jobs_and_rejects_terminal(monkeypatch):
    from app.jobs.recovery_policy import CANCELLED_BEFORE_START_ERROR, OPERATOR_CANCELLED_ERROR
    from app.services import task_run_admission as mod
    from app.services import task_run_worker

    task = NS(id=1, tenant_id=1, status="in_progress")
    monkeypatch.setattr(mod, "authorize_task_run", AsyncMock(return_value=task))

    projected = []

    async def _fake_project(session, tenant_id, run_id, job_id, status, *, code=None):
        projected.append((tenant_id, run_id, job_id, status, code))

    monkeypatch.setattr(task_run_worker, "project_job_status", _fake_project)

    # 1. Running run + running job -> job failed (OPERATOR_CANCELLED_ERROR), run cancelled
    observed_running = NS(id=19, task_id=1, revision=1, job_id=22329, status="running", result=None)
    job_running = NS(id=22329, status="running", error=None, finished_at=None)
    reloaded_cancelled = NS(
        id=19, task_id=1, revision=1, job_id=22329, status="cancelled", result={"code": "task_cancelled"}
    )
    session1 = _FakeSession([observed_running, job_running, reloaded_cancelled])

    receipt1 = await mod.task_run_service.cancel_run.__wrapped__(mod.task_run_service, 1, 19, session=session1)
    assert receipt1.status == "cancelled"
    assert job_running.status == "failed"
    assert job_running.error == OPERATOR_CANCELLED_ERROR
    assert job_running.finished_at is not None
    assert projected[-1] == (1, 19, 22329, "cancelled", "task_cancelled")
    assert session1.flushed is True

    # 2. Pending run + pending job -> job failed (CANCELLED_BEFORE_START_ERROR)
    observed_pending = NS(id=21, task_id=1, revision=1, job_id=22999, status="pending", result=None)
    job_pending = NS(id=22999, status="pending", error=None, finished_at=None)
    reloaded_pending_cancelled = NS(
        id=21, task_id=1, revision=1, job_id=22999, status="cancelled", result={"code": "task_cancelled"}
    )
    session2 = _FakeSession([observed_pending, job_pending, reloaded_pending_cancelled])

    receipt2 = await mod.task_run_service.cancel_run.__wrapped__(mod.task_run_service, 1, 21, session=session2)
    assert receipt2.status == "cancelled"
    assert job_pending.error == CANCELLED_BEFORE_START_ERROR

    # 3. Already cancelled is idempotent
    session3 = _FakeSession([reloaded_cancelled])
    receipt3 = await mod.task_run_service.cancel_run.__wrapped__(mod.task_run_service, 1, 19, session=session3)
    assert receipt3.status == "cancelled"

    # 4. Done run -> run_not_active
    done_run = NS(id=22, task_id=1, revision=1, job_id=23000, status="done", result=None)
    session4 = _FakeSession([done_run])
    with pytest.raises(mod.TaskRunAdmissionError, match="run_not_active"):
        await mod.task_run_service.cancel_run.__wrapped__(mod.task_run_service, 1, 22, session=session4)


@pytest.mark.asyncio
async def test_task_run_cancel_route_handles_json_csrf_and_errors(monkeypatch):
    from starlette.middleware.sessions import SessionMiddleware

    from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
    from app.web import task_surface

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret")
    app.include_router(task_surface.router, prefix="/web")

    monkeypatch.setattr(task_surface, "ensure_csrf", lambda _req, tok: tok == "valid")
    cancel_mock = AsyncMock(return_value=NS(run_id=19, status="cancelled"))
    monkeypatch.setattr(task_run_service, "cancel_run", cancel_mock)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test.local") as client:
        r_ok = await client.post(
            "/web/tasks/1/runs/19/cancel",
            data={"_csrf": "valid"},
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["ok"] is True
        assert r_ok.json()["status"] == "cancelled"
        assert r_ok.json()["terminal"] is True

        r_csrf = await client.post(
            "/web/tasks/1/runs/19/cancel",
            data={"_csrf": "bad"},
            headers={"Accept": "application/json"},
        )
        assert r_csrf.status_code == 403
        assert r_csrf.json()["code"] == "invalid_form"

        cancel_mock.side_effect = TaskRunAdmissionError("run_not_active")
        r_conflict = await client.post(
            "/web/tasks/1/runs/19/cancel",
            data={"_csrf": "valid"},
            headers={"Accept": "application/json"},
        )
        assert r_conflict.status_code == 409
        assert r_conflict.json()["code"] == "run_not_active"


def test_run_history_template_renders_stop_button_only_for_live_cancellable_runs():
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    env.filters["human_dt"] = lambda value, tz=None: str(value)

    live_receipt = {
        "run_id": 19,
        "task_id": 1,
        "status": "running",
        "status_label": "Выполняется",
        "effective_at": datetime(2026, 12, 10, 10, 16, tzinfo=timezone.utc),
        "scheduled": False,
        "waiting_reason": "",
        "phases": [],
        "live": True,
        "can_cancel": True,
    }
    done_receipt = {
        **live_receipt,
        "run_id": 18,
        "status": "done",
        "status_label": "Выполнено",
        "live": False,
        "can_cancel": False,
    }
    readonly_live = {**live_receipt, "run_id": 20, "can_cancel": False}

    html_editable = env.get_template("web/_task_run_history.html").render(
        receipts=[live_receipt, done_receipt], task_id=1, csrf="tok"
    )
    assert html_editable.count("Прервать работу") == 1
    assert 'action="/web/tasks/1/runs/19/cancel"' in html_editable

    html_readonly = env.get_template("web/_task_run_history.html").render(
        receipts=[readonly_live], task_id=1, csrf="tok"
    )
    assert "Прервать работу" not in html_readonly
