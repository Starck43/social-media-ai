"""Source-only doubles for retired VK pipeline refusal and retained receipts.

Successful execution after T101 belongs to canonical task.execute tests; this
harness never bypasses the retired schedule boundary or loads application I/O.
"""

import ast
from copy import deepcopy
from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from tests.shared.vk_research_journey import ROOT, journey_plan, load_plan_modules, module
from tests.source_import_isolation import load_isolated_source


def _extract(path, names, namespace):
    tree = ast.parse(path.read_text())
    selected = [
        node
        for node in tree.body
        if (isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names)
        or (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in node.targets))
    ]
    assert len(selected) == len(names)
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), namespace)
    return SimpleNamespace(**namespace)


class _Scope:
    def __init__(self, **values):
        self.__dict__.update(values)
        self.days = (self.end - self.start).days + 1


class ResearchHarness:
    def __init__(self):
        self.tenant_id = 3
        self.task = SimpleNamespace(id=7, tenant_id=3, cron_expr="@once", launch_job_id=99, sources=[])
        self.checkpoints = []
        self.load_task = AsyncMock(return_value=self.task)
        self.collect = AsyncMock(side_effect=AssertionError("Retired pipeline must not collect"))
        self.analyze = AsyncMock(side_effect=AssertionError("Retired pipeline must not analyze"))
        self.aggregate = AsyncMock(side_effect=self._aggregate)
        self.summarize = AsyncMock(return_value=("Synthetic summary", {"model": "mock", "cost": 0}))
        self.send = AsyncMock(side_effect=AssertionError("Preview must never send"))
        _, _, preparation = load_plan_modules()
        prepared = preparation.prepare_task_plan_create({}, journey_plan(), job_type="analyze")
        prepared.payload["source_ids"] = list(prepared.source_ids)
        self.snapshot = {"version": 1, "task_id": 7, "task_payload": prepared.payload, "once": True}
        self.retired = _extract(ROOT / "app/tasks/schedule_storage.py", {"ScheduleRetired"}, {}).ScheduleRetired
        self.pipeline = load_isolated_source(
            "_p8_t41_pipeline",
            ROOT / "app/services/task_pipeline.py",
            {
                "app.core.tenant_context": module("tenant", current_tenant_id=lambda: self.tenant_id),
                "app.tasks.schedule_storage": module("retired", ScheduleRetired=self.retired),
                "app.types": module("types", AgentActionType=SimpleNamespace(), BotTriggerType=SimpleNamespace()),
                "app.jobs": module(
                    "jobs",
                    handlers=SimpleNamespace(
                        _load_task=self.load_task, handle_collect=self.collect, handle_analyze=self.analyze
                    ),
                    progress=SimpleNamespace(pipeline_checkpoint=self._checkpoint),
                ),
                "app.services.ai.reporting": module(
                    "reporting", ReportScope=_Scope, normalize_digest_axis=lambda value: value
                ),
                "app.services.digest.builder": module(
                    "builder",
                    aggregate=self.aggregate,
                    _summarize=self.summarize,
                    render_digest=lambda data, **_: "Synthetic evidence https://vk.com/wall-100_1\n"
                    + data.get("coverage_note", ""),
                    broadcast_digest=self.send,
                ),
            },
        )
        self.results = _extract(
            ROOT / "app/services/task_results.py",
            {"PIPELINE_COUNT_KEYS", "outcome_counts", "_pipeline_outcome"},
            {"Any": Any},
        )

    async def _checkpoint(self, value):
        self.checkpoints.append(deepcopy(value))

    def payload(self, *, attempt=1, prior=None):
        return {
            "agent_task_id": 7,
            "job_id": 99,
            "attempts": attempt,
            "_trusted_initiated_by_user_id": 5,
            "_effective_snapshot": deepcopy(self.snapshot),
            "_prior_result": deepcopy(prior or {}),
        }

    async def _aggregate(self, period, source_ids, group_by, time_breakdown, scenario_id, *, report_scope):
        assert (period, source_ids, group_by, time_breakdown, scenario_id) == ("custom", [11], "sources", True, 42)
        assert report_scope.tenant_id == 3
        assert report_scope.source_ids == frozenset({11})
        assert (report_scope.start, report_scope.end) == (date(2026, 10, 19), date(2026, 10, 21))
        return {"stats": {"analyses": 0}}, None, None
