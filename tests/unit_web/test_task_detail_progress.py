"""Retry admission, enqueue outcomes, and date-window validation."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.models.managers.agent_task_manager import (
    AgentTaskManager,
    _busy_admission_receipt,
    _RetryAdmissionBusy,
    _RetryAdmissionTransaction,
)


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
    from tests.shared.legacy_enqueue import enqueue_task_run

    captured = {}

    async def fake_admit(_manager, task_id, **kwargs):
        captured.update(task_id=task_id, **kwargs)
        return {"status": "no_staged_content", "task_id": task_id, "reset_count": 0}

    monkeypatch.setattr(AgentTaskManager, "_admit_task_run", fake_admit)
    task_row = SimpleNamespace(id=21, tenant_id=7)

    job = await enqueue_task_run(task_row, retry_exhausted=True)

    assert job is None
    assert captured["task_id"] == 21
    assert captured["retry_exhausted"] is True


@pytest.mark.asyncio
async def test_enqueue_task_run_busy_retry_remains_a_conflict(monkeypatch):
    from app.jobs.source_activity import SourceJobBusy
    from tests.shared.legacy_enqueue import enqueue_task_run

    existing = SimpleNamespace(id=81, status="running")

    async def fake_admit(_manager, _task_id, **_kwargs):
        return {"status": "busy", "job": existing}

    monkeypatch.setattr(AgentTaskManager, "_admit_task_run", fake_admit)

    with pytest.raises(SourceJobBusy) as caught:
        await enqueue_task_run(SimpleNamespace(id=21, tenant_id=7), retry_exhausted=True)

    assert caught.value.job is existing


def test_retry_date_window_rejects_malformed_and_reversed_bounds():
    manager = AgentTaskManager

    with pytest.raises(ValueError):
        manager.resolve_cli_date_window({"start_date": "not-a-date"})
    with pytest.raises(ValueError):
        manager.resolve_cli_date_window({"start_date": "2026-03-02", "end_date": "2026-03-01"})
    assert manager.resolve_cli_date_window({"start_date": "2026-03-01"}) == (
        manager.parse_date("2026-03-01"),
        None,
    )
