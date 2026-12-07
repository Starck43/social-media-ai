"""Tests for shared job result summaries and source links."""

from datetime import datetime, timezone

from app.models import Job
from app.web.tasks import _job_summary, _source_links


def test_job_summary_collect_done():
    """The modal gets a headline plus named tiles — not one string of `k: v`.

    `источников: 2, собрано: 1, элементов: 12` read like config keys, and
    `собрано` next to `элементов` looked like two names for the same number.
    """
    job = type("J", (), {"job_type": "collect", "status": "done", "error": None})()
    job.result = {
        "sources": 2,
        "collected": 1,
        "empty": 1,
        "error": 0,
        "items": 12,
        "new_items": 3,
    }
    s = _job_summary(job)
    assert s["status"] == "done"
    assert s["title"] == "Сбор данных"
    # The headline is the *new* count: the platform re-serves the same posts, so
    # "12 collected" twice in a row said nothing about the second run.
    assert s["headline"]["value"] == 3
    assert s["headline"]["label"] == "Новых записей"
    tiles = {t["label"]: t["value"] for t in s["stats"]}
    assert tiles == {
        "источников опрошено": 2,
        "ответили данными": 1,
        "получено записей": 12,
        "без содержимого": 1,
        "ошибок": 0,
    }


def test_job_summary_collect_headline_falls_back_when_the_counter_is_absent():
    """Jobs written before `new_items` existed must not claim "0 новых".

    A missing counter means "not measured", so the headline falls back to the
    total that *was* recorded rather than inventing a zero.
    """
    job = type("J", (), {"job_type": "collect", "status": "done", "error": None})()
    job.result = {"sources": 1, "collected": 1, "items": 12}
    s = _job_summary(job)
    assert s["headline"]["value"] == 12


def test_job_summary_counts_failures_the_way_the_handler_writes_them():
    """The handler writes `error`, the modal used to read `failed`.

    Every run with a failed source therefore reported "ошибок: 0" — the counter
    could only ever be zero, which is worse than showing nothing.
    """
    job = type("J", (), {"job_type": "collect", "status": "done", "error": None})()
    job.result = {"sources": 2, "collected": 1, "empty": 0, "items": 12, "error": 1}
    s = _job_summary(job)
    tiles = {t["label"]: t["value"] for t in s["stats"]}
    assert tiles["ошибок"] == 1


def test_job_summary_pluralises_the_headline():
    job = type("J", (), {"job_type": "collect", "status": "done", "error": None})()
    job.result = {"items": 1}
    assert _job_summary(job)["headline"]["noun"] == "запись"
    job.result = {"items": 3}
    assert _job_summary(job)["headline"]["noun"] == "записи"
    job.result = {"items": 7}
    assert _job_summary(job)["headline"]["noun"] == "записей"


def test_job_summary_failed():
    job = type("J", (), {"job_type": "collect", "status": "failed", "error": "boom", "result": None})()
    s = _job_summary(job)
    assert s["status"] == "failed"
    assert s["error"] == "boom"
    assert s["title"] == "Сбор данных"


def test_job_summary_pending():
    job = type("J", (), {"job_type": "collect", "status": "pending", "error": None, "result": None})()
    # Real columns on `jobs`; the summary reports them so the modal can show
    # how long the job has been queued.
    job.created_at = datetime(2026, 10, 9, 20, 0, tzinfo=timezone.utc)
    job.started_at = None
    s = _job_summary(job, task_name="Ежедневный сбор")
    assert s["status"] == "pending"
    assert s["label"] == "Выполнение задачи «Ежедневный сбор»"


def test_job_summary_analyze_done():
    job = type("J", (), {"job_type": "analyze", "status": "done", "error": None})()
    job.result = {"sources": 1, "analyzed": 4, "actions_created": 2, "skipped": 0}
    s = _job_summary(job)
    assert s["status"] == "done"
    assert s["title"] == "Анализ данных"
    assert s["headline"]["value"] == 4
    tiles = {t["label"]: t["value"] for t in s["stats"]}
    assert tiles["действий создано"] == 2


# ── run outcomes (UX-02: succeeded / partial / skipped / no new data) ────────


def _done_job(job_type: str, result: dict):
    job = type("J", (), {"job_type": job_type, "status": "done", "error": None})()
    job.result = result
    return job


def test_collect_with_nothing_new_is_not_a_failure():
    """A clean run that found nothing is its own outcome, not a green zero.

    «Новых записей: 0» in the success box read as a broken run; the platform
    re-serves the same posts, so zero new is the normal steady state.
    """
    s = _job_summary(_done_job("collect", {"sources": 2, "collected": 2, "items": 40, "new_items": 0, "error": 0}))
    assert s["outcome"] == "no_data"
    assert s["outcome_label"] == "Новых данных нет"
    assert s["label"] == "Новых данных нет"
    assert s["outcome_note"]


def test_collect_with_failed_sources_is_partial():
    """Per-source failures are caught by the handler, so the job is `done`.

    Without the outcome the modal painted a half-broken run as a full success
    and the error count sat in a stat tile nobody reads.
    """
    s = _job_summary(_done_job("collect", {"sources": 2, "collected": 1, "items": 12, "new_items": 3, "error": 1}))
    assert s["outcome"] == "partial"
    assert s["outcome_label"] == "Выполнено частично"
    assert s["outcome_note"]


def test_collect_legacy_result_without_new_items_is_not_no_data():
    """Jobs recorded before `new_items` existed must not claim "nothing new"."""
    s = _job_summary(_done_job("collect", {"sources": 1, "collected": 1, "items": 12}))
    assert s["outcome"] == "ok"


def test_analyze_skipped_sources_are_distinct_from_nothing_to_analyse():
    """Skipped means no active scenario — a different fact and a different fix."""
    skipped = _job_summary(_done_job("analyze", {"sources": 2, "analyzed": 0, "actions_created": 0, "skipped": 2}))
    assert skipped["outcome"] == "skipped"
    assert skipped["outcome_label"] == "Пропущено"

    empty = _job_summary(_done_job("analyze", {"sources": 0, "analyzed": 0, "actions_created": 0, "skipped": 0}))
    assert empty["outcome"] == "no_data"


def test_prune_with_nothing_to_delete_is_no_data():
    s = _job_summary(_done_job("prune", {"deleted": 0}))
    assert s["outcome"] == "no_data"
    assert s["outcome_label"] == "Новых данных нет"


def test_clean_run_keeps_the_success_outcome():
    s = _job_summary(_done_job("collect", {"sources": 1, "collected": 1, "items": 5, "new_items": 5, "error": 0}))
    assert s["outcome"] == "ok"
    assert s["outcome_label"] == "Готово"
    assert "outcome_note" not in s


# ── _source_links (run-now modal → source page) ─────────────────────────────


def test_source_links_point_at_each_source_of_the_run():
    """The modal is a summary, not the data — each source must be one click away."""
    job = type("J", (), {"job_type": "collect", "status": "done", "error": None})()
    job.result = {
        "per_source": [
            {"source_id": 7, "name": "Кигель", "items": 32, "outcome": "collected"},
            {"source_id": 9, "name": "Наталья Русских", "items": 0, "outcome": "empty"},
            {"source_id": 10, "name": "Сломанный", "items": 0, "outcome": "error"},
        ]
    }
    links = _source_links(job)
    assert [link["source_id"] for link in links] == [7, 9, 10]
    assert links[0]["note"] == "32 записи"
    assert links[1]["note"] == "без новых данных"
    assert links[2]["note"] == "ошибка"
    assert links[2]["error"] is True


def test_source_links_report_analysis_counts_for_an_analyze_run():
    job = type("J", (), {"job_type": "analyze", "status": "done", "error": None})()
    job.result = {"per_source": [{"source_id": 4, "name": "Канал", "analyzed": 3, "actions": 1}]}
    links = _source_links(job)
    assert links[0]["note"] == "3 анализа"


def test_source_links_are_empty_without_the_breakdown():
    """Jobs written before `per_source` existed get no links, not invented ones."""
    job = type("J", (), {"job_type": "collect", "status": "done", "error": None})()
    job.result = {"sources": 1, "collected": 1, "items": 53, "collected_sources": ["Кигель"]}
    assert _source_links(job) == []


# ── job status endpoint ─────────────────────────────────────────────────────
