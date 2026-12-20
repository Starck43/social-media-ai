"""Isolated permission and tenant contracts for the chat workspace panel."""

from __future__ import annotations

import json
from contextlib import contextmanager
from types import ModuleType, SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.source_import_isolation import load_isolated_source

__source_only__ = True


def _module(name, **values):
    module = ModuleType(name)
    module.__dict__.update(values)
    return module


def _request(*, user=SimpleNamespace(id=7), tenant_id=12, can_chat=True, task_view=True):
    return SimpleNamespace(
        state=SimpleNamespace(
            web_user=user,
            tenant_id=tenant_id,
            web_perms=SimpleNamespace(can_open_chat=can_chat),
        ),
        _task_view=task_view,
    )


def _load_workspace(monkeypatch, *, rows=(), calls=None):
    calls = calls if calls is not None else []
    active_tenant = {"id": None}

    @contextmanager
    def tenant_scope(tenant_id):
        previous = active_tenant["id"]
        active_tenant["id"] = tenant_id
        try:
            yield
        finally:
            active_tenant["id"] = previous

    async def picker_page(user_id, *, search, offset, limit):
        calls.append(("page", active_tenant["id"], user_id, search, offset, limit))
        page = rows[offset : offset + limit]
        return [{"id": f"task:{row.id}", "name": row.name} for row in page], len(rows) > offset + limit

    deps = _module("app.web.deps", perms_can=lambda request, model, action: request._task_view)
    tenant = _module("app.core.tenant_context", tenant_scope=tenant_scope)
    chat = _module("app.services.task_chat", task_chat_service=SimpleNamespace(picker_page=picker_page))
    module = load_isolated_source(
        "app.web._p8_t42_chat_workspace_under_test",
        "app/web/chat_workspace.py",
        imports={
            "app.web.deps": deps,
            "app.core.tenant_context": tenant,
            "app.services.task_chat": chat,
        },
    )
    return module, calls, active_tenant


@pytest.mark.parametrize(
    "web_request",
    [
        _request(user=None),
        _request(user=SimpleNamespace(id="7")),
        _request(tenant_id=None),
        _request(can_chat=False),
        _request(task_view=False),
    ],
    ids=["no-user", "invalid-user-id", "no-active-workspace", "chat-denied", "task-view-denied"],
)
async def test_task_picker_denies_before_query(web_request, monkeypatch):
    module, calls, _ = _load_workspace(monkeypatch)

    response = await module.workspace_tasks(web_request, search="", offset=0)

    assert response.status_code == 403
    assert calls == []


async def test_picker_is_bounded_and_filters_to_active_workspace(monkeypatch):
    rows = [SimpleNamespace(id=index, name=f"Task {index}") for index in range(1, 23)]
    module, calls, active_tenant = _load_workspace(monkeypatch, rows=rows)

    response = await module.workspace_tasks(_request(), search="", offset=20)

    assert response.status_code == 200
    body = json.loads(response.body)
    assert body == {
        "tasks": [{"id": "task:21", "name": "Task 21"}, {"id": "task:22", "name": "Task 22"}],
        "next_offset": None,
    }
    assert ("page", 12, 7, "", 20, module.PAGE_SIZE) in calls
    assert active_tenant["id"] is None


async def test_picker_search_treats_wildcards_as_literal_text(monkeypatch):
    module, calls, _ = _load_workspace(monkeypatch)

    response = await module.workspace_tasks(_request(), search="100%_ready", offset=0)

    assert response.status_code == 200
    assert ("page", 12, 7, "100%_ready", 0, module.PAGE_SIZE) in calls


def test_fastapi_rejects_out_of_range_picker_offset_before_query(monkeypatch):
    module, calls, _ = _load_workspace(monkeypatch)
    app = FastAPI()
    app.include_router(module.router)

    @app.middleware("http")
    async def add_workspace_identity(request, call_next):
        request.state.web_user = SimpleNamespace(id=7)
        request.state.tenant_id = 12
        request.state.web_perms = SimpleNamespace(can_open_chat=True)
        request._task_view = True
        return await call_next(request)

    response = TestClient(app).get("/workspace/tasks?offset=10001")

    assert response.status_code == 422
    assert calls == []


def test_retired_snapshot_and_last_job_cancel_routes_are_not_mounted(monkeypatch):
    module, calls, _ = _load_workspace(monkeypatch)
    app = FastAPI()
    app.include_router(module.router, prefix="/web/chat")
    client = TestClient(app)
    assert client.get("/web/chat/workspace/tasks/44").status_code == 404
    assert client.post("/web/chat/workspace/tasks/44/cancel").status_code == 404
    assert calls == []


@pytest.mark.parametrize("endpoint", ["cards", "panel"])
@pytest.mark.parametrize("can_chat, status", [(True, 410), (False, 403)])
async def test_retired_selection_cannot_read_cards_or_prioritize_a_decision(monkeypatch, endpoint, can_chat, status):
    module, calls, _ = _load_workspace(monkeypatch)
    read = getattr(module, f"workspace_{endpoint}")
    response = await read(_request(can_chat=can_chat), task_id=44, context_type=None, context_id=None, boundary=None)
    assert response.status_code == status
    assert response.headers.get("cache-control") == "no-store" or status == 403
    assert not {"runs", "materials", "cards", "decisions"}.intersection(json.loads(response.body))
    assert calls == []
