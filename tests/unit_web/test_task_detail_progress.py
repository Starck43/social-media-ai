"""Task detail run panel stays scoped to its task and role-filtered."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.models.managers.agent_task_manager import (
    _busy_admission_receipt,
    _RetryAdmissionBusy,
    _RetryAdmissionTransaction,
)
from app.web import task_presenters, tasks

ROOT = Path(__file__).resolve().parents[2]


class _Query:
    def __init__(self, value):
        self.value = value
        self.criteria = ()
        self.kwargs = {}

    def filter(self, *criteria, **kwargs):
        self.criteria = criteria
        self.kwargs = kwargs
        return self

    def order_by(self, *ordering):
        self.ordering = ordering
        return self

    async def first(self):
        return self.value

    def __await__(self):
        async def _resolve():
            return self.value

        return _resolve().__await__()


async def _async_value(value):
    return value


class _FakeTransaction:
    def __init__(self):
        self.exit_exception = None
        self.rolled_back = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, _traceback):
        self.exit_exception = exc
        self.rolled_back = exc_type is not None
        return False


class _FakeSession:
    def __init__(self):
        self.transaction = _FakeTransaction()

    def begin(self):
        return self.transaction


@pytest.mark.asyncio
async def test_retry_busy_rolls_back_before_returning_the_legacy_receipt():
    session = _FakeSession()
    job = SimpleNamespace(id=81)
    transaction = _RetryAdmissionTransaction(session)

    async with transaction:
        raise _RetryAdmissionBusy(job)

    assert session.transaction.rolled_back is True
    assert session.transaction.exit_exception.job is job
    assert transaction.busy_job is job
    assert _busy_admission_receipt(21, job) == {"status": "busy", "task_id": 21, "job": job}


@pytest.mark.asyncio
async def test_enqueue_task_run_forwards_retry_and_returns_no_staged_content(monkeypatch):
    from app.jobs.enqueue import enqueue_task_run

    captured = {}

    async def fake_admit(_manager, task_id, **kwargs):
        captured.update(task_id=task_id, **kwargs)
        return {"status": "no_staged_content", "task_id": task_id, "reset_count": 0}

    monkeypatch.setattr(tasks.AgentTaskManager, "_admit_task_run", fake_admit)
    task_row = SimpleNamespace(id=21, tenant_id=7)

    job = await enqueue_task_run(task_row, retry_exhausted=True)

    assert job is None
    assert captured["task_id"] == 21
    assert captured["retry_exhausted"] is True


@pytest.mark.asyncio
async def test_enqueue_task_run_busy_retry_remains_a_conflict(monkeypatch):
    from app.jobs.enqueue import enqueue_task_run
    from app.jobs.source_activity import SourceJobBusy

    existing = SimpleNamespace(id=81, status="running")

    async def fake_admit(_manager, _task_id, **_kwargs):
        return {"status": "busy", "job": existing}

    monkeypatch.setattr(tasks.AgentTaskManager, "_admit_task_run", fake_admit)

    with pytest.raises(SourceJobBusy) as caught:
        await enqueue_task_run(SimpleNamespace(id=21, tenant_id=7), retry_exhausted=True)

    assert caught.value.job is existing


def test_task_run_panel_hides_admin_diagnostics_for_regular_operator(monkeypatch):
    request = SimpleNamespace()
    task = SimpleNamespace(name="Scoped task")
    job = SimpleNamespace(id=44, job_type="analyze", status="done", result={})
    monkeypatch.setattr(task_presenters, "_job_summary", lambda *_args: {"status": "done", "stats": [{"value": 2}]})
    monkeypatch.setattr(task_presenters, "_source_links", lambda _job: [{"source_id": 8, "name": "Source"}])
    monkeypatch.setattr(task_presenters, "_raw_coverage", lambda _job: [{"source_id": 8, "percent": 50}])
    monkeypatch.setattr(task_presenters, "_lane_run_rows", lambda _job: _async_value([]))
    monkeypatch.setattr(task_presenters, "_diagnostics_view", lambda _job: {"job_id": 44, "error_code": "timeout"})
    monkeypatch.setattr(
        task_presenters, "perms_can", lambda _request, resource, action: (resource, action) == ("source", "view")
    )
    monkeypatch.setattr(task_presenters, "_diagnostics_admin", lambda _request: False)

    panel = tasks._task_run_panel_data(request, task, job)

    assert panel["summary"]["stats"] == [{"value": 2}]
    assert panel["summary"]["raw_coverage"] == [{"source_id": 8, "percent": 50}]
    assert "diagnostics" not in panel["summary"]
    assert panel["sources"][0]["source_id"] == 8


def test_task_run_panel_keeps_legacy_status_and_scope_when_task_has_no_job(monkeypatch):
    request = SimpleNamespace(state=SimpleNamespace(web_user=None))
    task = SimpleNamespace(name="Scoped task", last_status="queued", last_run_at=datetime.now(timezone.utc))
    monkeypatch.setattr(task_presenters, "perms_can", lambda *_args: False)

    panel = tasks._task_run_panel_data(request, task, None, run_scope={"total": 4, "active": 3, "platforms": 2})

    assert panel["job"] is None
    assert panel["summary"] is None
    # A task without a live Job reports its receipt as history, never as a queue state.
    assert panel["legacy_status_label"] == "последний запуск ожидал очереди"
    assert panel["run_scope"] == {"total": 4, "active": 3, "platforms": 2}


def test_task_run_panel_includes_allowlisted_diagnostics_only_for_admin(monkeypatch):
    request = SimpleNamespace()
    task = SimpleNamespace(name="Scoped task")
    job = SimpleNamespace(id=44, job_type="analyze", status="failed", result={})
    monkeypatch.setattr(
        task_presenters, "_job_summary", lambda *_args: {"status": "failed", "error": "secret raw provider exception"}
    )
    monkeypatch.setattr(task_presenters, "_source_links", lambda _job: [])
    monkeypatch.setattr(task_presenters, "_raw_coverage", lambda _job: [])
    monkeypatch.setattr(task_presenters, "_lane_run_rows", lambda _job: _async_value([]))
    monkeypatch.setattr(task_presenters, "_diagnostics_view", lambda _job: {"job_id": 44, "error_code": "timeout"})
    monkeypatch.setattr(task_presenters, "perms_can", lambda *_args: False)
    monkeypatch.setattr(task_presenters, "_diagnostics_admin", lambda _request: True)

    panel = tasks._task_run_panel_data(request, task, job)

    assert panel["summary"]["error"] == "Задача завершилась с ошибкой. Повторите запуск позже."
    assert panel["summary"]["diagnostics"] == {"job_id": 44, "error_code": "timeout"}
    assert "secret raw provider exception" not in repr(panel)
    assert "raw_coverage" not in panel["summary"]


@pytest.mark.asyncio
async def test_task_run_scope_reads_windowed_backlog_only_with_source_view(monkeypatch):
    from app.models.collection.collected_item import CollectedItem
    from app.models.collection.source import Source
    from app.models.managers.collected_item_manager import CollectedItemManager

    sources = [
        SimpleNamespace(
            id=8,
            tenant_id=7,
            is_active=True,
            platform_id=1,
            params={"cli_dates": {"start_date": "2026-01-01"}},
        ),
        SimpleNamespace(
            id=9,
            tenant_id=7,
            is_active=True,
            platform_id=2,
            params={"cli_dates": {"start_date": "bad-date"}},
        ),
    ]
    monkeypatch.setattr(Source, "objects", SimpleNamespace(filter=lambda **_kwargs: _Query(sources)))
    monkeypatch.setattr(task_presenters, "_task_source_ids", lambda _task_id: _async_value([8, 9]))
    captured = {}

    async def aggregate(windows):
        captured["windows"] = windows
        return {"pending": 5, "exhausted": 2, "eligible": 3}

    def bound_aggregate(manager, windows):
        assert manager.model is CollectedItem
        return aggregate(windows)

    monkeypatch.setattr(CollectedItemManager, "backlog_counts_for_sources", bound_aggregate)
    task = SimpleNamespace(id=21, tenant_id=7, job_type="analyze", payload={})

    denied_scope = await tasks._task_run_scope(task, include_raw=False)
    assert "raw_backlog" not in denied_scope
    assert captured == {}

    visible_scope = await tasks._task_run_scope(task, include_raw=True)
    assert visible_scope["raw_backlog"] == {
        "pending": 5,
        "exhausted": 2,
        "eligible": 3,
        "unknown_sources": 1,
    }
    assert captured["windows"] == [
        {
            "source_id": 8,
            "start_date": tasks.AgentTaskManager.parse_date("2026-01-01"),
            "end_date": None,
        }
    ]


def test_retry_date_window_rejects_malformed_and_reversed_bounds():
    manager = tasks.AgentTaskManager

    with pytest.raises(ValueError):
        manager.resolve_cli_date_window({"start_date": "not-a-date"})
    with pytest.raises(ValueError):
        manager.resolve_cli_date_window({"start_date": "2026-03-02", "end_date": "2026-03-01"})
    assert manager.resolve_cli_date_window({"start_date": "2026-03-01"}) == (
        manager.parse_date("2026-03-01"),
        None,
    )


@pytest.mark.asyncio
async def test_task_llm_diagnostics_are_loaded_only_for_admin_and_exact_task_job(monkeypatch):
    from app.models.managers.llm_attempt_manager import LLMAttemptManager

    captured = []

    async def summary(_self, task_id, job_id):
        captured.append((task_id, job_id))
        return {"model": "model-a", "provider": "provider-a", "succeeded": 2, "failed": 1}

    monkeypatch.setattr(LLMAttemptManager, "task_run_summary", summary)
    monkeypatch.setattr(task_presenters, "_diagnostics_admin", lambda _request: True)
    request = SimpleNamespace()
    task = SimpleNamespace(id=21)
    job = SimpleNamespace(id=31)
    panel = {"summary": {"diagnostics": {"job_id": 31}}}

    await tasks._attach_task_llm_diagnostics(request, task, job, panel)

    assert captured == [(21, 31)]
    assert panel["summary"]["diagnostics"]["model"] == "model-a"
    assert panel["summary"]["diagnostics"]["succeeded"] == 2
