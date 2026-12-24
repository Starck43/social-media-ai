from app.web.tasks import _run_outcome


def test_unified_collection_failures_make_analyze_outcome_partial():
    assert _run_outcome("analyze", {"analyzed": 4, "collection_errors": 1}) == "partial"
    assert _run_outcome("analyze", {"analyzed": 4, "collection_rate_limited": 1}) == "partial"
