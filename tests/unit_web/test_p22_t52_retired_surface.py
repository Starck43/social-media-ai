"""Retirement keeps canonical progress and ends legacy navigation safely."""

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.web import task_routes, task_surface

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_agent_only_hub_reaches_terminal_forbidden(monkeypatch):
    monkeypatch.setattr(task_surface, "_can", lambda _request, resource: resource == "agenttask")
    app = FastAPI()
    app.include_router(task_surface.router, prefix="/web")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/web/tasks", follow_redirects=True)
    assert response.status_code == 403
    assert not response.history


@pytest.mark.asyncio
async def test_old_editor_resolves_agent_namespace_not_canonical_id(monkeypatch):
    from starlette.responses import RedirectResponse

    from app.services.planner.legacy_migration import AGENT_NAMESPACE

    seen = []

    async def resolve(request, namespace, legacy_id, *, edit=False):
        seen.append((namespace, legacy_id, edit))
        return RedirectResponse("/web/tasks/901?edit=1#task-editor-summary", status_code=302)

    monkeypatch.setattr(task_surface, "legacy_task_link", resolve)
    request = SimpleNamespace(query_params={"task_id": "17"})
    response = await task_routes.legacy_tasks_list(request)
    assert seen == [(AGENT_NAMESPACE, 17, True)]
    assert response.headers["location"] == "/web/tasks/901?edit=1#task-editor-summary"


def test_retired_templates_are_absent_and_canonical_progress_survives():
    retired = ("tasks", "task_detail", "task_edit", "task_run_progress", "source_analysis_progress")
    for name in retired:
        assert not (ROOT / f"app/web/templates/web/{name}.html").exists()
    for name in ("_run_progress", "_task_run_live", "_task_run_history", "_task_run_modal"):
        assert (ROOT / f"app/web/templates/web/{name}.html").is_file()
    assert (ROOT / "app/static/js/task-run-modal.js").is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,method", [("collect", "POST"), ("analyze", "POST"), ("toggle", "POST"), ("analysis-progress", "GET")]
)
async def test_source_has_no_direct_execution_routes(action, method):
    from app.web.sources import router

    app = FastAPI()
    app.include_router(router, prefix="/web")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(method, f"/web/sources/17/{action}")
    assert response.status_code in {404, 405}


@pytest.mark.parametrize("processed,total,expected", [(5, 10, 50), (0, 0, None), (5, None, None), (None, 10, None)])
def test_canonical_live_counts_keep_unknown_denominators(processed, total, expected):
    import json
    from datetime import datetime, timezone

    from app.core.pii import encrypt_pii
    from app.web.task_progress import canonical_run_progress

    now = datetime.now(timezone.utc)
    run = SimpleNamespace(
        id=1,
        status="running",
        effective_at=now,
        trigger_id=None,
        result={},
        admitted_inputs_encrypted=encrypt_pii(
            json.dumps({"plan": {"steps": [{"name": "collect", "operation": "social.collect"}]}})
        ),
    )
    job = SimpleNamespace(
        status="running",
        locked_at=now,
        attempts=1,
        result={
            "progress": {
                "attempt": 1,
                "total": 1,
                "completed": 0,
                "items": [],
                "records": {"collection": {"processed": processed, "total": total, "source_total": 1, "segments": []}},
            }
        },
    )
    phase = canonical_run_progress(run, job)["phases"][0]
    assert (phase["processed"], phase["total"], phase["percent"]) == (processed, total, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_id", ["0", "-1", "bad", "2147483648", "9" * 5000])
async def test_invalid_legacy_query_is_a_safe_hub_redirect(raw_id):
    response = await task_routes.legacy_tasks_list(SimpleNamespace(query_params={"task_id": raw_id}))
    assert response.status_code == 303
    assert response.headers["location"] == "/web/tasks"
