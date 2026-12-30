"""P16-T07: collection phase distinguishes newly staged rows from returned
rows; analysis failure renders a readable phrase."""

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
        effective_at=datetime(2026, 12, 9, 20, 38, tzinfo=timezone.utc),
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


def _macro(phases):
    env = Environment(
        loader=ChoiceLoader(
            [
                DictLoader({"base.html": "{% block content %}{% endblock %}"}),
                FileSystemLoader(ROOT / "app/web/templates"),
            ],
        ),
        autoescape=select_autoescape(("html",)),
    )
    return env.from_string(
        '{% from "web/_run_progress.html" import canonical_phases %}{{ canonical_phases(phases) }}'
    ).render(phases=phases)


def test_collection_phase_sums_staged_new_rows_across_sources():
    from app.web.task_progress import canonical_run_progress

    view = canonical_run_progress(
        _run(
            status="done",
            steps={
                "collect": {
                    "status": "done",
                    "count": 7,
                    "sources": [
                        {"source_id": 2939, "status": "done", "count": 4},
                        {"source_id": 2939, "staged_items": 1},
                        {"source_id": 2940, "status": "done", "count": 3},
                        {"source_id": 2940, "staged_items": 2},
                    ],
                },
                "analyze": {"status": "done", "count": 1},
            },
        )
    )
    collect = view["phases"][0]
    assert collect["processed"] == 7
    # 1 + 2 discriminates a sum from both last-value and max projections.
    assert collect["new_received"] == 3


def test_discovery_lane_entries_do_not_block_staged_sum():
    from app.web.task_progress import canonical_run_progress

    view = canonical_run_progress(
        _run(
            status="done",
            steps={
                "collect": {
                    "status": "done",
                    "count": 4,
                    "sources": [
                        {"source_id": 2939, "status": "done", "count": 3},
                        {"source_id": 2939, "staged_items": 1},
                        {"source_id": 2939, "lane": "vk_post_search", "status": "done", "count": 1},
                    ],
                },
                "analyze": {"status": "done", "count": 1},
            },
        )
    )
    assert view["phases"][0]["new_received"] == 1


def test_collection_phase_without_complete_staging_measurement_stays_plain():
    from app.web.task_progress import canonical_run_progress

    view = canonical_run_progress(
        _run(
            status="done",
            steps={
                "collect": {
                    "status": "done",
                    "count": 7,
                    "sources": [
                        {"source_id": 2939, "status": "done", "count": 4},
                        {"source_id": 2939, "staged_items": 1},
                        {"source_id": 2940, "status": "done", "count": 3},
                        {"source_id": 2940, "staged_items": None},
                    ],
                },
                "analyze": {"status": "done", "count": 1},
            },
        )
    )
    collect = view["phases"][0]
    assert "new_received" not in collect
    assert "новых" not in _macro(view["phases"])


def test_macro_shows_new_count_and_analysis_failure_phrase():
    from app.web.task_progress import _step_error_note, canonical_run_progress

    assert _step_error_note("analysis_unavailable") == "Ошибка: анализ не выполнен"
    view = canonical_run_progress(
        _run(
            status="failed",
            steps={
                "collect": {
                    "status": "done",
                    "count": 5,
                    "sources": [
                        {"source_id": 2939, "status": "done", "count": 5},
                        {"source_id": 2939, "staged_items": 0},
                    ],
                },
                "analyze": {"status": "unavailable", "error": "analysis_unavailable"},
            },
        )
    )
    html = _macro(view["phases"])
    assert "Получено записей: 5 (новых: 0)" in html
    assert "Ошибка: анализ не выполнен" in html
