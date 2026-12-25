"""Focused web contracts for composed task editing and safe stage results."""

from __future__ import annotations

import sys
from types import ModuleType

import pytest

from app.services import task_results
from app.services.task_plans import read_saved_task_plan, task_plan_block
from tests.shared import legacy_task_forms as tasks

__source_only__ = True


def _form_plan(*, digest_window, include_collection=True):
    return tasks._task_plan_from_form(
        "Research local posts",
        ["vk"],
        "all",
        [],
        4,
        "analyze",
        "0 9 * * *",
        {"collection": {"queries": ["repair"]}},
        "rolling",
        3,
        "Europe/Kirov",
        compose_digest=True,
        digest_window_type=digest_window["type"],
        digest_rolling_days=digest_window.get("days", 7),
        digest_start_date=digest_window.get("start", ""),
        digest_end_date=digest_window.get("end", ""),
        digest_group_by="topic_chains",
        digest_time_breakdown=True,
        include_collection=include_collection,
    )


def test_historical_composed_form_keeps_collection_and_fixed_report_windows_independent():
    plan = _form_plan(
        digest_window={"type": "fixed", "start": "2026-01-03", "end": "2026-01-08"},
    )
    assert plan["version"] == 2
    assert plan["window"] == {"type": "rolling", "days": 3}
    assert plan["pipeline"]["stages"] == ["collect", "analyze", "digest"]
    assert plan["digest"] == {
        "window": {"type": "fixed", "start": "2026-01-03", "end": "2026-01-08"},
        "group_by": "topic_chains",
        "time_breakdown": True,
    }
    assert plan["trigger"]["timezone"] == "Europe/Kirov"


def test_saved_plan_keeps_analyze_digest_pipeline_and_rolling_report():
    original = _form_plan(
        digest_window={"type": "rolling", "days": 11},
        include_collection=False,
    )
    roundtrip = task_plan_block(read_saved_task_plan({"task_plan": original}))
    assert roundtrip["pipeline"] == {"stages": ["analyze", "digest"]}
    assert roundtrip["digest"] == original["digest"]


def test_historical_composed_form_rejects_out_of_bounds_rolling_report_window():
    with pytest.raises(ValueError):
        _form_plan(digest_window={"type": "rolling", "days": 0})


def test_pipeline_result_projection_preserves_partial_counts_and_redacts_raw_errors():
    raw = {
        "pipeline": {
            "version": 1,
            "stages": {
                "collect": {
                    "state": "completed",
                    "result": {
                        "status": "partial",
                        "counts": {"collected": 7, "private_provider_detail": 991},
                        "error": "provider secret",
                    },
                },
                "analyze": {"state": "completed", "result": {"status": "completed", "counts": {"analyzed": 5}}},
                "digest": {
                    "state": "completed",
                    "result": {
                        "status": "skipped",
                        "generated": False,
                        "preview_text": "must stay hidden",
                        "report_start": "2026-01-03",
                        "report_end": "2026-01-08",
                    },
                },
            },
        }
    }
    projected = task_results._pipeline_outcome(raw, can_view_preview=False)
    assert projected["stages"]["collect"] == {"status": "partial", "counts": {"collected": 7}}
    assert projected["stages"]["analyze"]["counts"] == {"analyzed": 5}
    digest = projected["stages"]["digest"]
    assert digest["status"] == "skipped"
    assert digest["generated"] is not True
    assert "preview_text" not in digest
    assert "provider secret" not in repr(projected)


async def test_pipeline_reader_resolves_only_scoped_delivery_ledger_for_preview_right(monkeypatch):
    calls = []
    module = ModuleType("app.services.task_digest_delivery")

    db = object()

    async def read_delivery(reference, *, session):
        assert session is db
        calls.append(reference)
        return {
            "status": "partial",
            "sent_parts": 1,
            "total_parts": 2,
            "target": "must-not-escape",
        }

    module.read_task_digest_delivery = read_delivery
    monkeypatch.setitem(sys.modules, "app.services.task_digest_delivery", module)
    raw = {
        "pipeline": {
            "stages": {
                "digest": {
                    "state": "completed",
                    "result": {"generated": True, "text": "report body", "preview_text": "report body"},
                }
            }
        },
        "task_digest_delivery": {"run_id": 23, "generation": "generation-1", "target": "untrusted"},
    }

    hidden = await task_results.task_pipeline_outcome(raw, can_view_preview=False, session=db)
    assert calls == []
    assert "preview_text" not in hidden["stages"]["digest"]
    visible = await task_results.task_pipeline_outcome(raw, can_view_preview=True, session=db)
    assert calls == [{"run_id": 23, "generation": "generation-1"}]
    assert visible["stages"]["digest"]["preview_text"] == "report body"
    assert visible["stages"]["digest"]["delivery"] == {
        "status": "partial",
        "sent_parts": 1,
        "total_parts": 2,
    }
    assert "target" not in repr(visible)
