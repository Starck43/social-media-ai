from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.models import AgentScenario
from app.web.tasks import (
    _normalize_web_job_type,
    _payload_from_form,
    _run_outcome,
    _web_job_type_choices,
)
from tests.shared.legacy_web_form import _unified_analysis_scenario_block


def test_web_hides_collection_type_and_normalizes_legacy_submission():
    choices = _web_job_type_choices()

    assert "collect" not in {value for value, _label in choices}
    assert ("analyze", "📊 Анализ соцсетей") in choices
    assert _normalize_web_job_type("collect") == "analyze"
    assert _normalize_web_job_type("digest") == "digest"


def test_web_collect_form_becomes_unified_analysis_and_keeps_dates():
    payload = _payload_from_form("collect", "2025-01-01", "2025-02-01")

    assert payload["collect_before_analyze"] is True
    assert payload["cli_dates"]["start_date"] == "2025-01-01"
    assert payload["cli_dates"]["end_date"] == "2025-02-01"


def test_unified_collection_failures_make_analyze_outcome_partial():
    assert _run_outcome("analyze", {"analyzed": 4, "collection_errors": 1}) == "partial"
    assert _run_outcome("analyze", {"analyzed": 4, "collection_rate_limited": 1}) == "partial"


@pytest.mark.asyncio
async def test_unified_web_analysis_requires_a_scenario_or_active_default(monkeypatch):
    manager = AgentScenario.objects

    async def no_scenario(**_kwargs):
        return None

    async def no_default(**_kwargs):
        return None

    monkeypatch.setattr(manager, "get", no_scenario)
    monkeypatch.setattr(manager, "get_default_scenario", no_default)

    assert await _unified_analysis_scenario_block(9, None) == "создайте активный сценарий и выберите его для анализа"

    async def active_default(**_kwargs):
        return object()

    monkeypatch.setattr(manager, "get_default_scenario", active_default)
    assert await _unified_analysis_scenario_block(9, None) is None
