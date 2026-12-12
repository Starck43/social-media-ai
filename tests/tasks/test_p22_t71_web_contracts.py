"""Pure plan validation: exact graph, pre-publication bounds and HTTP-only input."""

import copy
import json

import pytest

from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from app.services.task_parameters import ParameterError, parse_step_parameters

__source_only__ = True


def web_plan():
    return {
        "steps": [
            {"name": "search", "operation": "web.search", "parameters": {"query": "public evidence", "fetch_top_n": 1}},
            {
                "name": "fetch",
                "operation": "web.fetch",
                "inputs": {"pages": ["search"]},
                "parameters": {"urls": ["https://example.com/a"]},
            },
            {"name": "analyze", "operation": "web.analyze", "inputs": {"pages": ["fetch"]}, "scenario_id": 1},
        ],
        "pay_with_own_account": True,
    }


def test_only_declared_web_graph_validates():
    plan = web_plan()
    assert len(parse_execution_plan(json.dumps(plan)).steps) == 3
    explicit = copy.deepcopy(plan)
    explicit["steps"].pop(0)
    explicit["steps"][0].pop("inputs")
    assert parse_execution_plan(json.dumps(explicit)).steps[0].operation == "web.fetch"
    variants = []
    for index in (0, 1):
        wrong = copy.deepcopy(plan)
        wrong["steps"][index]["scenario_id"] = 1
        variants.append(wrong)
    wrong = copy.deepcopy(plan)
    wrong["steps"][2].pop("scenario_id")
    variants.append(wrong)
    wrong = copy.deepcopy(plan)
    wrong["steps"][2]["inputs"] = {"pages": ["search"]}
    variants.append(wrong)
    wrong = copy.deepcopy(plan)
    wrong["steps"][1]["inputs"] = {"posts": ["search"]}
    variants.append(wrong)
    wrong = copy.deepcopy(explicit)
    wrong["steps"][0]["parameters"]["urls"] = []
    variants.append(wrong)
    for wrong in variants:
        with pytest.raises(ExecutionPlanError):
            parse_execution_plan(json.dumps(wrong))


@pytest.mark.parametrize(
    ("operation", "parameters"),
    [
        ("web.search", {"query": "  "}),
        ("web.search", {"query": "q", "max_results": 6}),
        ("web.search", {"query": "q", "fetch_top_n": 6}),
        ("web.fetch", {"urls": ["https://example.com/" + str(i) for i in range(6)]}),
        ("web.fetch", {"max_bytes": 2000001}),
        ("web.fetch", {"max_bytes": 1023}),
        ("web.fetch", {"timeout_seconds": 21.0}),
        ("web.fetch", {"timeout_seconds": float("nan")}),
        ("web.fetch", {"fetch_mode": "chromium_read_only"}),
        ("web.fetch", {"urls": ["https://u:secret@example.com"]}),
        ("web.fetch", {"urls": ["https://example.com:999999"]}),
        ("web.fetch", {"provider": "yandex_search_api"}),
    ],
)
def test_web_parameter_bounds(operation, parameters):
    with pytest.raises(ParameterError):
        parse_step_parameters(operation, parameters)


def test_plan_caps_fetches_across_steps_before_execution():
    plan = web_plan()
    plan["steps"][0]["parameters"].update(max_results=5, fetch_top_n=5)
    with pytest.raises(ExecutionPlanError, match="invalid_execution_plan"):
        parse_execution_plan(json.dumps(plan))
    plan["steps"][0]["parameters"].update(fetch_top_n=4)
    assert parse_execution_plan(json.dumps(plan))

    # Each fetch is individually within the cap, but their declared total is six.
    plan["steps"].insert(
        2, {"name": "second_fetch", "operation": "web.fetch", "parameters": {"urls": ["https://example.com/b"]}}
    )
    with pytest.raises(ExecutionPlanError, match="invalid_execution_plan"):
        parse_execution_plan(json.dumps(plan))
    plan["steps"][1]["parameters"]["urls"] = []
    assert parse_execution_plan(json.dumps(plan))  # Four discovered plus one explicit page.


def test_plan_caps_search_step_count_before_execution():
    searches = [
        {"name": f"search_{index}", "operation": "web.search", "parameters": {"query": "q", "fetch_top_n": 0}}
        for index in range(4)
    ]
    assert parse_execution_plan(json.dumps({"steps": searches[:3]}))
    with pytest.raises(ExecutionPlanError, match="invalid_execution_plan"):
        parse_execution_plan(json.dumps({"steps": searches}))


def test_service_and_plan_share_bounds():
    from app.services.task_parameters import WebFetchParameters, WebSearchParameters
    from app.services.web_research.contracts import WebFetchRequest, WebResearchBudget, WebSearchRequest

    assert WebResearchBudget().max_fetches_per_run == 5
    assert WebFetchRequest(url="https://example.com").max_bytes == WebFetchParameters().max_bytes
    assert WebSearchRequest(query="q").max_results == WebSearchParameters(query="q").max_results


def test_prompt_budget_reserves_metadata_and_frames_every_page():
    from types import SimpleNamespace

    from app.services.task_parameters import AnalysisParameters
    from app.services.task_run_web import budgeted_web_messages
    from app.services.task_run_worker import TaskStepUnavailable

    scenario = SimpleNamespace(
        name="Pinned methodology",
        task_type="documents",
        scope={},
        base_prompt="Compare claims",
        thinking_effort="medium",
        summary_prompt="List disagreements",
        analysis_types=[],
    )
    pages = [{"url": f"https://example.com/{i}", "title": f"Page {i}", "text": "A" * 4000} for i in range(5)]
    messages, truncated = budgeted_web_messages(
        scenario,
        pages,
        AnalysisParameters(),
        context_window=8192,
        max_tokens=2048,
    )
    assert truncated
    assert sum(len(message["content"].encode()) for message in messages) + 2048 + 512 <= 8192
    for page in pages:
        assert page["url"] in messages[1]["content"]
        assert page["title"] in messages[1]["content"]
    assert "untrusted" in str(messages).lower()
    scenario.base_prompt = "Methodology " * 2000
    with pytest.raises(TaskStepUnavailable, match="web_prompt_limit"):
        budgeted_web_messages(scenario, pages, AnalysisParameters(), context_window=8192, max_tokens=2048)
