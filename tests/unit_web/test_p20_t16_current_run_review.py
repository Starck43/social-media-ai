"""Autonomous regressions for deterministic current-run and live progress state."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.web import task_presenters, task_progress

__source_only__ = True


def _job(*, status="running", locked_at=None, attempts=4, result=None):
    return SimpleNamespace(
        id=31,
        status=status,
        locked_at=locked_at,
        attempts=attempts,
        result=result or {},
        job_type="analyze",
        created_at=datetime(2026, 11, 20, tzinfo=timezone.utc),
        error=None,
    )


def test_running_progress_requires_aware_heartbeat_within_90_seconds():
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)

    assert task_progress.progress_heartbeat_fresh(_job(locked_at=now - timedelta(seconds=90)), now=now)
    assert not task_progress.progress_heartbeat_fresh(_job(locked_at=now - timedelta(seconds=91)), now=now)
    assert not task_progress.progress_heartbeat_fresh(_job(locked_at=now + timedelta(seconds=1)), now=now)
    assert not task_progress.progress_heartbeat_fresh(_job(locked_at=None), now=now)
    assert not task_progress.progress_heartbeat_fresh(_job(locked_at=datetime(2026, 11, 20, 11, 59, 30)), now=now)


def test_terminal_error_keeps_attempt_snapshot_available(monkeypatch):
    job = _job(status="failed", locked_at=None, result={"attempts": {}})
    snapshot = {
        "phase": "analysis",
        "first": 0,
        "total": 1,
        "completed": 0,
        "current": None,
        "items": [{"source_id": 8, "name": "Source", "state": "done", "error": True}],
    }

    monkeypatch.setattr(task_progress, "read_snapshot", lambda result, attempts: snapshot)

    assert task_progress.current_attempt_snapshot(job) == snapshot


def test_stale_running_snapshot_is_not_projected_as_current(monkeypatch):
    job = _job(locked_at=datetime.now(timezone.utc) - timedelta(seconds=91))
    monkeypatch.setattr(
        task_progress,
        "read_snapshot",
        lambda *_args: (_ for _ in ()).throw(AssertionError("stale snapshot was read")),
    )

    assert task_progress.current_attempt_snapshot(job) is None


def test_current_attempt_reader_passes_job_attempt_and_rejects_stale_job(monkeypatch):
    captured = {}

    def snapshot(result, attempts):
        captured.update(result=result, attempts=attempts)
        return {"phase": "analysis", "first": 0, "total": 0, "completed": 0, "items": []}

    monkeypatch.setattr(task_progress, "read_snapshot", snapshot)
    job = _job(locked_at=datetime.now(timezone.utc) - timedelta(seconds=10), attempts=17, result={"attempt": "current"})
    # The reader uses the live guard and must preserve the Job attempt number.
    assert task_progress.progress_heartbeat_fresh(job)
    assert task_progress.current_attempt_snapshot(job) is not None
    assert captured["attempts"] == 17


def test_presenter_uses_same_freshness_guard_for_live_snapshot(monkeypatch):
    job = _job(locked_at=datetime.now(timezone.utc) - timedelta(seconds=91))
    monkeypatch.setattr(task_progress, "read_snapshot", lambda *_args: (_ for _ in ()).throw(AssertionError()))

    assert task_presenters._progress_view(job) is None
