"""Public web task graph and handler doubles. No database or external transport."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import task_run_results
from app.services import task_run_web as web
from app.services.ai import llm_client
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from app.services.task_parameters import plan_requires_paid_model
from app.services.task_run_worker import validate_runtime_plan
from app.services.web_research import ProviderCapabilityConfig, WebResearchRefusal, WebResearchService
from app.services.workspace.task_results_view import _web_result
from app.utils.error_kinds import classify_error
from app.web.task_editor import web_plan

__source_only__ = True
CTX = SimpleNamespace(tenant_id=1, principal_id=3, job_id=5)
FORM = {"web_mode": "global", "web_query": "Compare public claims", "schedule_type": "once"}


async def _steps():
    raw, sources = await web_plan(None, (1, 3), FORM)
    assert not sources
    return parse_execution_plan(json.dumps(raw)).steps


async def test_default_is_versioned_and_bounded_not_a_social_source():
    raw, _ = await web_plan(None, (1, 3), FORM)
    plan = parse_execution_plan(json.dumps(raw))
    assert not plan.bindings and not plan.social_plan
    assert [s.operation for s in plan.steps] == ["web.search", "web.fetch", "web.analyze"]
    assert plan.steps[0].parameters["source"] == "global_web"
    assert plan.steps[2].parameters["method"] == "brief_v1" and plan.steps[2].scenario_id is None
    assert plan.pay_with_own_account and plan_requires_paid_model(plan)
    assert plan.trigger.type == "once"
    raw["steps"][2]["scenario_id"] = 9
    with pytest.raises(ExecutionPlanError):
        parse_execution_plan(json.dumps(raw))
    del raw["steps"][2]["parameters"]["method"]
    assert parse_execution_plan(json.dumps(raw)).steps[2].scenario_id == 9
    with pytest.raises(ValueError):
        await web_plan(None, (1, 3), FORM | {"web_scenario_id": "bad"})


@pytest.mark.parametrize(
    "index,patch",
    [
        (0, {"source": "social"}),
        (0, {"fetch_top_n": 0}),
        (0, {"provider": "stub"}),
        (1, {"fetch_mode": "chromium_read_only"}),
        (2, {"method": "unknown"}),
        (2, {"method": None}),
    ],
)
async def test_refuse_invalid_binding_or_method(index, patch):
    raw, _ = await web_plan(None, (1, 3), FORM)
    raw["steps"][index]["parameters"].update(patch)
    with pytest.raises(ExecutionPlanError):
        parse_execution_plan(json.dumps(raw))


@pytest.fixture
def service(monkeypatch):
    fixture = WebResearchService()
    monkeypatch.setattr(web, "web_research_service", fixture)
    monkeypatch.setattr(web, "get_current_user", lambda: SimpleNamespace(id=3))
    monkeypatch.setattr(fixture, "research", AsyncMock())
    monkeypatch.setattr(fixture, "fetch_page", AsyncMock())
    monkeypatch.setattr(
        llm_client, "chat_with_fallback", AsyncMock(return_value={"content": "Claim [2]. Unknown [8]."})
    )
    return fixture


def _ready(service):
    service.capability_config = ProviderCapabilityConfig(
        yandex_api_key="fixture", yandex_folder_id="fixture", yandex_live_enabled=True
    )
    service.yandex_runner = AsyncMock()


async def _run():
    search, fetch, analyze = await _steps()
    result = await web.search_pages(None, CTX, search, {}, ())
    pages = await web.fetch_pages(None, CTX, fetch, {"pages": [result.output]}, ())
    return (await web.analyze_pages(None, CTX, analyze, {"pages": [pages.output]}, ())).references[0]


@pytest.mark.parametrize("state", ["disabled", "unconfigured", "empty", "refusal", "unexpected_stub"])
async def test_empty_or_unavailable_search_never_invents_evidence_or_spends_on_analysis(service, state):
    if state == "unconfigured":
        service.capability_config = ProviderCapabilityConfig(yandex_live_enabled=True)
    elif state != "disabled":
        _ready(service)
        service.research.return_value = SimpleNamespace(
            provider_used="yandex_search_api",
            is_stub=state == "unexpected_stub",
            discovery_state="empty",
            discarded_hits=0,
            search_hits=[],
        )
        if state == "refusal":
            service.research.side_effect = WebResearchRefusal("provider_unavailable")
    ref = await _run()
    assert ref["citations"] == [] and "no_pages" in ref["uncertainty"] and not ref["is_stub"]
    if state in {"disabled", "unconfigured"}:
        service.research.assert_not_awaited()
        assert ref["refusals"][0]["code"] == "provider_" + state
    elif state == "empty":
        assert "empty_search" in ref["uncertainty"] and not ref["refusals"]
    else:
        assert ref["refusals"][0]["code"] == "provider_unavailable"
    service.fetch_page.assert_not_awaited()
    llm_client.chat_with_fallback.assert_not_awaited()


async def test_only_observed_citations_reach_results(service):
    _ready(service)
    urls = ["https://a.example/unused", "https://b.example/used"]
    hits = [SimpleNamespace(model_dump=lambda mode, url=url: {"url": url}) for url in urls]
    service.research.return_value = SimpleNamespace(
        provider_used="yandex_search_api", is_stub=False, discovery_state="partial", discarded_hits=1, search_hits=hits
    )
    service.fetch_page.side_effect = [
        SimpleNamespace(
            canonical_url=url,
            is_stub=False,
            title="Public",
            content_hash="hash",
            fetched_at=datetime.now(timezone.utc),
            saved_snippet_id=None,
            untrusted_body="synthetic text",
        )
        for url in urls
    ]
    ref = await _run()
    args = service.research.await_args
    assert args.args[0] == {
        "query": FORM["web_query"],
        "provider": "yandex_search_api",
        "max_results": 3,
        "fetch_top_n": 0,
        "save_evidence": False,
    }
    assert args.kwargs["require_durable"] and all(
        c.kwargs["require_durable"] for c in service.fetch_page.await_args_list
    )
    assert ref["method"] == "brief_v1" and ref["scenario_id"] is None
    assert {"partial_search", "unknown_citation"}.issubset(ref["uncertainty"])
    assert [item["index"] for item in ref["citations"]] == [2]
    assert [item["url"] for item in ref["uncited"]] == urls[:1]
    result = _web_result(SimpleNamespace(id=1), ref)
    assert result["run_id"] == 1 and result["citations"][0]["url"] == urls[1]
    assert "synthetic text" not in repr(result)
    assert "Compare public claims" in str(llm_client.chat_with_fallback.await_args.args[0])
    assert llm_client.chat_with_fallback.await_args.kwargs["personal_billing_execution"]["job_id"] == 5


@pytest.mark.parametrize(
    "reason,length,input_clipped,limits",
    [
        ("stop", 80, False, ()),
        ("length", 80, False, ("provider_output_limit",)),
        ("max_tokens", 80, False, ("provider_output_limit",)),
        ("stop", web.MAX_SUMMARY_CHARS + 1, False, ("stored_output_limit",)),
        ("length", web.MAX_SUMMARY_CHARS + 1, False, ("provider_output_limit", "stored_output_limit")),
        ("stop", 80, True, ()),
    ],
)
async def test_analysis_output_limits_are_not_input_truncation(service, reason, length, input_clipped, limits):
    step = (await _steps())[2]
    page = {
        "url": "https://example.org/observed",
        "title": "Observed",
        "text": "Synthetic page",
        "text_truncated": input_clipped,
        "content_hash": "fixture",
        "fetched_at": "2026-12-24T12:00:00+00:00",
        "saved_snippet_id": None,
    }
    inputs = {"pages": [[{"kind": "web_pages", "pages": [page], "queries": [], "refusals": [], "is_stub": False}]]}
    summary = "Observed [1].".ljust(length, "x")
    llm_client.chat_with_fallback.return_value = {"content": summary, "finish_reason": reason}
    output = await web.analyze_pages(None, CTX, step, inputs, ())
    ref = _web_result(SimpleNamespace(id=1), output.references[0])
    assert ref["summary"] == summary[: web.MAX_SUMMARY_CHARS]
    assert ref["uncertainty"] == (["truncated"] if input_clipped else list(limits))
    assert ref["text_truncated"] is input_clipped
    assert [link["url"] for link in ref["citations"]] == [page["url"]]
    assert output.coverage == (({"lane": "web_analysis", "status": "unavailable"},) if limits else ())
    llm_client.chat_with_fallback.assert_awaited_once()


@pytest.mark.parametrize("error,code", [(ValueError, "value_error"), (TypeError, "unexpected_error")])
async def test_malformed_upstream_errors_use_bounded_worker_categories(service, error, code):
    step = (await _steps())[2]
    entry = {"kind": "unexpected"} if error is ValueError else {"kind": "web_pages", "pages": None}
    with pytest.raises(error) as failure:
        await web.analyze_pages(None, CTX, step, {"pages": [[entry]]}, ())
    assert classify_error(failure.value) == code
    llm_client.chat_with_fallback.assert_not_awaited()


async def test_permission_loss_is_not_partial_coverage(service, monkeypatch):
    _ready(service)
    service.research.side_effect = WebResearchRefusal("permission_denied")
    with pytest.raises(PermissionError):
        await _run()
    monkeypatch.setattr(task_run_results, "_permits", lambda identity, model, action: model in identity[1])
    run = SimpleNamespace(tenant_id=1)
    both = {"source", "aianalytics"}
    for identity in ((2, both), (1, {"source"}), (1, {"aianalytics"})):
        assert not task_run_results.may_read_web_artifact(run, identity, "web_analysis")
    assert task_run_results.may_read_web_artifact(run, (1, both), "web_analysis")


async def test_runtime_preview_refuses_unavailable_and_legacy_stock(monkeypatch, service):
    from app.services import web_research

    monkeypatch.setattr(web_research, "web_research_service", service)
    raw, _ = await web_plan(None, (1, 3), FORM)
    plan = parse_execution_plan(json.dumps(raw))
    with pytest.raises(ExecutionPlanError, match="provider_disabled"):
        validate_runtime_plan(plan)
    validate_runtime_plan(plan, check_discovery=False)
    _ready(service)
    validate_runtime_plan(plan)
    service.research.assert_not_awaited()
    del raw["steps"][0]["parameters"]["source"]
    with pytest.raises(ExecutionPlanError):
        parse_execution_plan(json.dumps(raw))
    explicit, _ = await web_plan(None, (1, 3), FORM | {"web_mode": "urls", "web_urls": "https://research.example/doc"})
    assert [s.operation for s in parse_execution_plan(json.dumps(explicit)).steps] == ["web.fetch", "web.analyze"]


async def test_real_discovery_boundary_with_in_memory_authorization(monkeypatch):
    from app.services import task_execution_plans, web_research
    from app.services.task_source_eligibility import public_search_choice

    service = WebResearchService()
    _ready(service)
    service.yandex_runner.return_value = []
    admission = AsyncMock(return_value=service.budget_tracker.snapshot(CTX.tenant_id, "default"))
    monkeypatch.setattr(service, "_authorize_and_consume_durable", admission)
    monkeypatch.setattr(web, "web_research_service", service)
    monkeypatch.setattr(web_research, "web_research_service", service)
    monkeypatch.setattr(web, "get_current_user", lambda: SimpleNamespace(id=3))
    monkeypatch.setattr(task_execution_plans, "_permits", lambda *args: True)
    choice = public_search_choice((1, 3, "owner"))
    assert choice["available"] and choice["parameters"] == {"source": "global_web"}
    assert "fixture" not in repr(choice)
    result = await web.search_pages(None, CTX, (await _steps())[0], {}, ())
    admission.assert_awaited_once()
    service.yandex_runner.assert_awaited_once_with(FORM["web_query"], 3)
    assert result.references[0]["discovery_state"] == "empty" and not result.references[0]["is_stub"]
    monkeypatch.setattr(task_execution_plans, "_permits", lambda *args: False)
    assert public_search_choice((1, 3, "owner")) is None


async def test_mixed_source_survives_provider_loss_with_explicit_evidence(service):
    raw, _ = await web_plan(
        None, (1, 3), FORM | {"web_mode": "global_and_urls", "web_urls": "https://a.example/explicit"}
    )
    search, fetch, analyze = parse_execution_plan(json.dumps(raw)).steps
    service.fetch_page.return_value = SimpleNamespace(
        canonical_url="https://a.example/explicit",
        is_stub=False,
        title="Explicit",
        content_hash="hash",
        fetched_at=datetime.now(timezone.utc),
        saved_snippet_id=None,
        untrusted_body="synthetic text",
    )
    llm_client.chat_with_fallback.return_value = {"content": "Explicit source [1]."}
    found = await web.search_pages(None, CTX, search, {}, ())
    read = await web.fetch_pages(None, CTX, fetch, {"pages": [found.output]}, ())
    output = await web.analyze_pages(None, CTX, analyze, {"pages": [read.output]}, ())
    brief = output.references[0]
    assert brief["citations"][0]["url"] == "https://a.example/explicit"
    assert brief["refusals"] == [{"url": "", "code": "provider_disabled"}]
    assert read.coverage[0]["status"] == "unavailable"
    service.research.assert_not_awaited()
