"""P8-T56: a detail-page retry re-runs its own record; receipts then stop repeat analysis.

Requires the receipt tables in the test schema. LLM stages and capability admission are mocked boundaries;
the analyzer, handler, saves, receipts and staged retirement are real.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.core.permissions import operator_permission_scope
from app.core.tenant_context import tenant_scope
from app.models import (
    AgentScenario,
    AIAnalytics,
    AnalyzedContentReceipt,
    CollectedItem,
    Platform,
    Source,
)
from app.models.managers.agent_task_manager import AgentTaskManager
from app.services.ai.analysis_context import analysis_fingerprint
from app.services.ai.dedup import item_hash
from app.services.ai.scenario_schema import compile_scenario_output
from app.types import PeriodType, PlatformType, SourceType
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.legacy_task_deletion import delete_legacy_schedules

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = pytest.mark.tenancy


@pytest.fixture
async def retry_context(workspace):
    """Own tenant, source and scenario; reuse the seeded Telegram platform."""
    token = uuid.uuid4().hex[:12]
    tenant = workspace.tenants[0]
    with operator_permission_scope(), tenant_scope(tenant.id):
        platform = await Platform.objects.filter(platform_type=PlatformType.TELEGRAM).first()
        assert platform is not None
        source = await Source.objects.create(
            platform_id=platform.id,
            name="Retry record test",
            source_type=SourceType.CHANNEL,
            external_id=f"retry-{token}",
            params={},
            is_active=True,
        )
        scenario = await AgentScenario.objects.create(
            name=f"Retry scenario {uuid.uuid4().hex[:8]}",
            analysis_types=["sentiment"],
            content_types=["text"],
            scope={},
            base_prompt="Analyze {text}",
            media_overrides={},
            summary_prompt=None,
            max_tokens=128,
            output_schema={
                "type": "object",
                "properties": {"sentiment": {"type": "string"}},
                "required": ["sentiment"],
                "additionalProperties": False,
            },
            is_active=True,
            is_default=False,
        )
    yield source, scenario
    with operator_permission_scope(), tenant_scope(tenant.id):
        await delete_legacy_schedules(agent_scenario_id=scenario.id)
        await AnalyzedContentReceipt.objects.filter(source_id=source.id).delete()
        await AIAnalytics.objects.filter(source_id=source.id).delete()
        await CollectedItem.objects.filter(source_id=source.id).delete()
        await Source.objects.filter(id=source.id).delete()
        await AgentScenario.objects.filter(id=scenario.id).delete()


def _text_analyzer(monkeypatch, new_body: str, sample_size=None):
    """Replace the paid stages; assert the interaction they stand in for."""
    from app.services.ai import analyzer as analyzer_module

    calls = AsyncMock()

    async def analyze_text(self, text_items, agent_scenario, content_stats, platform_name, source, *args, **kwargs):
        await calls(text_items)
        hashes = [item_hash(item) for item in text_items[:sample_size]]
        return {
            "parsed": {"sentiment": "positive"},
            "_submitted_text_hashes": hashes,
        }

    monkeypatch.setattr(analyzer_module.AIAnalyzer, "_analyze_text", analyze_text)
    monkeypatch.setattr(analyzer_module.AIAnalyzer, "_analyze_images", AsyncMock(return_value=None))
    monkeypatch.setattr(analyzer_module.AIAnalyzer, "_analyze_videos", AsyncMock(return_value=None))
    monkeypatch.setattr(
        analyzer_module.AIAnalyzer,
        "_create_unified_summary",
        AsyncMock(return_value={"parsed": {"analysis_summary": new_body}, "topic_hint": "unrelated chain hint"}),
    )
    monkeypatch.setattr(analyzer_module.AIAnalyzer, "_journal_paid_attempts", AsyncMock(return_value=None))
    return calls


def _handler_boundaries(monkeypatch):
    from app.models.managers.entitlement_manager import EntitlementManager
    from app.services.ai.trigger_evaluator import trigger_evaluator
    from app.services.social.guards import guards_checker

    monkeypatch.setattr(trigger_evaluator, "should_analyze", AsyncMock(side_effect=lambda content, _task: content))
    monkeypatch.setattr(trigger_evaluator, "should_act", AsyncMock(return_value=False))
    monkeypatch.setattr(guards_checker, "check", AsyncMock(return_value=(True, None)))
    monkeypatch.setattr(EntitlementManager, "admit_execution", AsyncMock(return_value=None))


async def _stage(source, count):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    items = []
    for index in range(count):
        item = {"platform": "telegram", "external_id": f"retry-item-{index}", "text": f"retry text {index}"}
        await CollectedItem.objects.create(
            source_id=source.id,
            external_id=item["external_id"],
            content_hash=item_hash(item),
            platform="telegram",
            text=item["text"],
            published_at=now,
            selection_status="selected",
        )
        items.append(item)
    window = {
        "start_date": (now - timedelta(hours=1)).isoformat(),
        "end_date": (now + timedelta(hours=1)).isoformat(),
    }
    return items, window


@pytest.mark.asyncio
async def test_retry_updates_its_record_and_keeps_the_chain_step(retry_context, monkeypatch):
    from app.jobs import handlers

    source, scenario = retry_context
    fingerprint = "a" * 64
    original_date = date.today() - timedelta(days=2)
    chain = f"src_{source.id}_retry-chain"
    with operator_permission_scope(), tenant_scope(source.tenant_id):
        items, window = await _stage(source, 2)
        original = await AIAnalytics.objects.create(
            source_id=source.id,
            analysis_date=original_date,
            period_type=PeriodType.DAY,
            analysis_fingerprint=fingerprint,
            topic_chain_id=chain,
            chain_label="Retry chain",
            summary_data={"analysis_summary": "old body", "content_hashes": []},
        )
        calls = _text_analyzer(monkeypatch, "new body")
        _handler_boundaries(monkeypatch)
        result = await handlers.handle_analyze(
            {
                "source_ids": [source.id],
                "staged_window": window,
                "retry_analytics_id": original.id,
                "scenario_id": scenario.id,
            }
        )
        rows = list(await AIAnalytics.objects.filter(source_id=source.id))
        receipts = list(await AnalyzedContentReceipt.objects.filter(source_id=source.id))
    calls.assert_awaited_once()
    assert result["error"] == 0 and result["analyzed"] == 1
    assert [row.id for row in rows] == [original.id], "the retry must not add a sibling record"
    record = rows[0]
    assert record.analysis_date == original_date
    assert record.analysis_fingerprint == fingerprint
    assert record.topic_chain_id == chain, "a retry keeps the record's chain despite a different topic hint"
    assert record.summary_data["analysis_summary"] == "new body"
    assert sorted(r.content_hash for r in receipts) == sorted(item_hash(item) for item in items)
    assert {r.analysis_fingerprint for r in receipts} == {fingerprint}


@pytest.mark.asyncio
async def test_retry_receipts_stop_the_owning_task_from_paying_again(retry_context, monkeypatch):
    """The observed defect: a task-context record with no coverage, a retry, then the task again."""
    from app.jobs import handlers

    source, scenario = retry_context
    # The owning task carries a semantic target, so its context differs from a bare retry.
    task_payload = {"brands": ["Acme"]}
    task_fingerprint = analysis_fingerprint(
        scenario,
        task_payload=task_payload,
        output_schema=compile_scenario_output(scenario).schema,
    )
    bare_fingerprint = analysis_fingerprint(scenario, output_schema=compile_scenario_output(scenario).schema)
    assert task_fingerprint != bare_fingerprint
    with operator_permission_scope(), tenant_scope(source.tenant_id):
        task = await create_legacy_schedule(
            name=f"Retry owning task {uuid.uuid4().hex[:8]}",
            job_type="analyze",
            cron_expr="@once",
            payload=task_payload,
            agent_scenario_id=scenario.id,
            is_active=True,
        )
        assert await AgentTaskManager().add_sources(task.id, [source.id]) == 1
        items, window = await _stage(source, 2)
        # The task's earlier run saved a body but no coverage (its stage failed).
        original = await AIAnalytics.objects.create(
            source_id=source.id,
            analysis_date=date.today(),
            period_type=PeriodType.DAY,
            analysis_fingerprint=bare_fingerprint,
            summary_data={"analysis_summary": "old body", "content_hashes": []},
        )
        calls = _text_analyzer(monkeypatch, "retry body", sample_size=1)
        _handler_boundaries(monkeypatch)
        retry = await handlers.handle_analyze(
            {
                "source_ids": [source.id],
                "staged_window": window,
                "retry_analytics_id": original.id,
                "scenario_id": scenario.id,
                "keep_raw": True,
            }
        )
        assert retry["analyzed"] == 1
        calls.assert_awaited_once()
        calls.reset_mock()
        task_run = await handlers.handle_analyze({"agent_task_id": task.id})
        calls.assert_awaited_once()
        submitted = {item_hash(item) for item in calls.await_args.args[0]}
        assert len(submitted) == 1
        receipts = list(await AnalyzedContentReceipt.objects.filter(source_id=source.id))
        assert {receipt.content_hash for receipt in receipts} == {item_hash(item) for item in items}
        assert len(receipts) == 2
        assert {receipt.analysis_fingerprint for receipt in receipts} == {bare_fingerprint, task_fingerprint}
        assert await CollectedItem.objects.filter(source_id=source.id).count() == 0
        await _stage(source, 2)
        calls.reset_mock()
        final_run = await handlers.handle_analyze({"agent_task_id": task.id})
    calls.assert_not_awaited()
    assert task_run["analyzed"] == 1
    assert final_run["analyzed"] == 0


@pytest.mark.asyncio
async def test_missing_retry_record_never_runs_as_a_fresh_context(retry_context, monkeypatch):
    from app.jobs import handlers

    source, scenario = retry_context
    with operator_permission_scope(), tenant_scope(source.tenant_id):
        await _stage(source, 1)
        window = {"start_date": "2020-01-01T00:00:00+00:00", "end_date": "2100-01-01T00:00:00+00:00"}
        calls = _text_analyzer(monkeypatch, "must not run")
        _handler_boundaries(monkeypatch)
        result = await handlers.handle_analyze(
            {
                "source_ids": [source.id],
                "staged_window": window,
                "retry_analytics_id": 2147483647,
                "scenario_id": scenario.id,
            }
        )
        rows = list(await AIAnalytics.objects.filter(source_id=source.id))
    calls.assert_not_awaited()
    assert result["analyzed"] == 0 and result["error"] == 1
    assert result["per_source"][0]["error_code"] == "retry_target_unavailable"
    assert rows == []
