"""Offline record progress and worker phase handoff regressions."""

import asyncio
from types import SimpleNamespace as NS

import pytest

from app.jobs.progress import ProgressSession, ProgressStopped
from app.jobs.progress_metrics import read_metrics, record_metrics


@pytest.mark.parametrize("value", [True, -1, "5", 10**10, {}, None])
def test_invalid_counts_are_never_success(value):
    m = record_metrics([NS(id=1)], [{"source_id": 1, "raw_processed": value, "raw_selected": 10}], "analysis")
    assert m["processed"] is None


def test_over_window_totals_are_aggregated_before_bounding():
    rows = [{"source_id": i, "raw_processed": i, "raw_selected": i + 1} for i in range(1, 151)]
    m = record_metrics([NS(id=i) for i in range(1, 151)], rows, "analysis", complete=True)
    assert len(m["segments"]) == 51 and m["segments"][-1]["source_id"] == 0
    assert m["processed"] == sum(range(1, 151)) and m["total"] == sum(range(2, 152))
    assert sum(r["processed"] for r in m["segments"]) == m["processed"]


def test_metrics_reader_strips_extra_data_and_rejects_overcount():
    data = {
        "processed": 11,
        "total": 10,
        "source_total": 1,
        "segments": [{"source_id": 1, "processed": 11, "total": 10, "secret": "SYNTHETIC"}],
        "token": "SYNTHETIC",
    }
    m = read_metrics(data)
    assert m["processed"] is None and m["segments"][0]["processed"] is None
    assert "SYNTHETIC" not in str(m)


def test_phase_handoff_includes_last_collection_row_and_cancellation_propagates():
    async def run():
        snapshots = []

        async def writer(_claim, value):
            snapshots.append(value)
            return True

        sources = [NS(id=1, name="A"), NS(id=2, name="B")]
        rows = []
        session = ProgressSession(NS(job_type="analyze"), writer=writer)
        await session.begin_phase("collection")
        await session.step(sources, rows)
        rows.append({"source_id": 1, "items": 4, "outcome": "collected"})
        await session.step(sources, rows)
        rows.append({"source_id": 2, "items": 6, "outcome": "collected"})
        await session.begin_phase("analysis")
        await session.step(sources, [])
        assert snapshots[-1]["records"]["collection"]["total"] == 10

        async def cancelled(*_a):
            raise asyncio.CancelledError()

        session = ProgressSession(NS(job_type="analyze"), writer=cancelled)
        with pytest.raises(asyncio.CancelledError):
            await session.step(sources, [])

        async def lost(*_a):
            return False

        session = ProgressSession(NS(job_type="analyze"), writer=lost)
        with pytest.raises(ProgressStopped):
            await session.step(sources, [])

    asyncio.run(run())
