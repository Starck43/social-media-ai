"""Exercise the actual task methodology route without database/runtime imports."""

import ast
import asyncio
import builtins
import json
import re
from pathlib import Path
from types import SimpleNamespace as Namespace
from typing import Literal
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException, Request
from starlette.datastructures import FormData
from starlette.responses import RedirectResponse


class PlannerConflict(Exception):
    pass


class ValidationError(Exception):
    pass


def load_route(modules, flash):
    path = Path(__file__).resolve().parents[2] / "app" / "web" / "task_surface.py"
    names = {"_task_redirect", "task_hub_save_methodology"}
    functions = [item for item in ast.parse(path.read_text()).body if getattr(item, "name", "") in names]
    for function in functions:
        function.decorator_list = []
        # Explicit test arguments replace the route's injected FastAPI Path parameter.
        if function.name == "task_hub_save_methodology":
            function.args.defaults = []

    def import_mock(name, *args, **kwargs):
        if name in modules:
            return modules[name]
        return builtins.__import__(name, *args, **kwargs)

    context = {
        "__builtins__": {**vars(builtins), "__import__": import_mock},
        "re": re,
        "json": json,
        "Literal": Literal,
        "HTTPException": HTTPException,
        "Request": Request,
        "RedirectResponse": RedirectResponse,
        "PlannerConflict": PlannerConflict,
        "PlannerUnavailable": FileNotFoundError,
        "_form_checked": lambda *_args, **_kwargs: None,
        "_is_embedded": lambda *_: True,
        "add_flash": lambda _request, kind, message: flash.append((kind, message)),
    }
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec"), context)
    return context["task_hub_save_methodology"]


@pytest.mark.parametrize("outcome", ["draft_validation", "save_validation", "conflict", "success"])
def test_only_methodology_validation_failure_redirects_with_attempt_nonce(outcome):
    nonce = "dcebc793-056b-4c52-9ca5-26f974698b52"
    request = Namespace(form=AsyncMock(return_value=FormData({"expected_version": "7", "_methodology_attempt": nonce})))

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

    save = AsyncMock(return_value={"revision": 5})
    draft = AsyncMock()
    task = Namespace(version=7)
    if outcome == "save_validation":
        save.side_effect = ValidationError("model_unavailable")
    if outcome == "conflict":
        save.side_effect = PlannerConflict()
    stored = Namespace(definition_encrypted='{"plan": {}, "methodology": {}}')

    def read_draft(_form, **_kwargs):
        if outcome == "draft_validation":
            raise ValueError("invalid input")
        return draft, None

    modules = {
        "app.core.database": Namespace(async_session_maker=Session),
        "app.core.pii": Namespace(PIIError=RuntimeError, decrypt_pii=lambda value: value),
        "app.services.ai.scenario": Namespace(PlanLimitError=ValidationError),
        "app.services.ai.scenario_schema": Namespace(ScenarioSchemaError=ValidationError),
        "app.services.execution_plan_contracts": Namespace(ExecutionPlanError=ValidationError),
        "app.services.planner.canonical_tasks": Namespace(
            task_service=Namespace(action_actor=AsyncMock(return_value=(1, 2)), _task=AsyncMock(return_value=task))
        ),
        "app.services.task_execution_plans": Namespace(
            _primary_scenario_id_from_plan_dict=lambda _plan: 3,
            execution_plan_service=Namespace(_revision=AsyncMock(return_value=stored), save_task_methodology=save),
        ),
        "app.types": Namespace(ActionType=Namespace(VIEW="view"), ScenarioTaskType=Namespace(normalize=str)),
        "app.web.scenarios": Namespace(
            _draft_from_form=read_draft, _load_models_for_request=AsyncMock(return_value=[])
        ),
    }
    flash = []
    response = asyncio.run(load_route(modules, flash)(request, 135))
    assert response.status_code == 303
    location = urlsplit(response.headers["location"])
    assert location.path == "/web/tasks/135" and location.fragment == "task-editor-summary"
    query = parse_qs(location.query)
    if outcome in {"draft_validation", "save_validation"}:
        assert query["methodology_failed"] == [nonce]
        assert flash[-1][0] == "error"
    else:
        assert "methodology_failed" not in query
        assert flash[-1][0] == ("warning" if outcome == "conflict" else "success")
    if outcome == "draft_validation":
        save.assert_not_awaited()
    else:
        assert save.await_args.kwargs["expected_version"] == 7
