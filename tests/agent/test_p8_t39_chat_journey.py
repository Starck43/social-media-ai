"""Permission-filtered task reopening for chat follow-up."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.permissions import PermissionDeniedError, permission_scope
from app.core.tenant_context import tenant_scope
from app.services.task_results import _task_definition, task_configuration
from app.types import ActionType

__source_only__ = True


def _plan() -> dict:
    return {
        "version": 1,
        "goal": "Find recent public updates",
        "platforms": ["vk"],
        "source_scope": "selected",
        "source_ids": [7],
        "collection": {"limit": 20, "queries": ["public update"]},
        "window": {"type": "rolling", "days": 14},
        "scenario_id": 12,
        "trigger": {"type": "once"},
        "api_token": "PRIVATE_TOKEN_SENTINEL",
    }


def _task(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(
        id=4,
        name="Research [request-123]",
        job_type="analyze",
        is_active=False,
        last_status="ok",
        cron_expr="@once",
        payload=payload,
    )


def _read_grants() -> frozenset[tuple[str, ActionType]]:
    return frozenset(
        {
            ("agenttask", ActionType.VIEW),
            ("source", ActionType.VIEW),
            ("agentscenario", ActionType.VIEW),
        }
    )


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def __await__(self):
        async def resolved():
            return self.rows

        return resolved().__await__()


async def test_task_configuration_denial_happens_before_any_query(monkeypatch):
    import app.models

    task_get = AsyncMock()
    monkeypatch.setattr(app.models, "AgentTask", SimpleNamespace(objects=SimpleNamespace(get=task_get)))
    user = SimpleNamespace(id=7, is_active=True)

    with tenant_scope(2), permission_scope(user, member_grants=frozenset()):
        with pytest.raises(PermissionDeniedError):
            await task_configuration(4)

    task_get.assert_not_awaited()


async def test_task_configuration_returns_canonical_plan_without_raw_payload(monkeypatch):
    import app.models
    from app.models.managers.agent_task_manager import AgentTaskManager

    task_get = AsyncMock(return_value=_task({"task_plan": _plan(), "provider_token": "SECRET_SENTINEL"}))
    monkeypatch.setattr(app.models, "AgentTask", SimpleNamespace(objects=SimpleNamespace(get=task_get)))
    monkeypatch.setattr(
        app.models,
        "Source",
        SimpleNamespace(objects=SimpleNamespace(filter=lambda **kwargs: _Rows([SimpleNamespace(id=7)]))),
    )
    monkeypatch.setattr(AgentTaskManager, "get_sources", AsyncMock(return_value=[7]))
    user = SimpleNamespace(id=7, is_active=True)
    grants = _read_grants()

    with tenant_scope(2), permission_scope(user, member_grants=grants):
        result = await _task_definition(await app.models.AgentTask.objects.get(id=4))

    assert result["plan_status"] == "available"
    assert result["plan"]["goal"] == "Find recent public updates"
    assert result["plan"]["source_ids"] == [7]
    assert result["plan"]["window"] == {"type": "rolling", "days": 14}
    assert result["plan"]["scenario_id"] == 12
    assert "PRIVATE_TOKEN_SENTINEL" not in str(result)
    assert "SECRET_SENTINEL" not in str(result)
    assert "api_token" not in str(result)


async def test_task_configuration_hides_stale_selected_scope(monkeypatch):
    import app.models
    from app.models.managers.agent_task_manager import AgentTaskManager

    monkeypatch.setattr(
        app.models,
        "AgentTask",
        SimpleNamespace(objects=SimpleNamespace(get=AsyncMock(return_value=_task({"task_plan": _plan()})))),
    )
    monkeypatch.setattr(AgentTaskManager, "get_sources", AsyncMock(return_value=[8]))
    user = SimpleNamespace(id=7, is_active=True)

    with tenant_scope(2), permission_scope(user, member_grants=_read_grants()):
        result = await _task_definition(await app.models.AgentTask.objects.get(id=4))

    assert result["plan"] is None
    assert result["plan_status"] == "scope_changed"


async def test_task_configuration_hides_source_scope_without_source_view(monkeypatch):
    import app.models
    from app.models.managers.agent_task_manager import AgentTaskManager

    task_get = AsyncMock(return_value=_task({"task_plan": _plan()}))
    get_sources = AsyncMock(return_value=[7])
    monkeypatch.setattr(app.models, "AgentTask", SimpleNamespace(objects=SimpleNamespace(get=task_get)))
    monkeypatch.setattr(AgentTaskManager, "get_sources", get_sources)
    user = SimpleNamespace(id=7, is_active=True)

    with (
        tenant_scope(2),
        permission_scope(
            user, member_grants=frozenset({("agenttask", ActionType.VIEW), ("agentscenario", ActionType.VIEW)})
        ),
    ):
        result = await _task_definition(await app.models.AgentTask.objects.get(id=4))

    assert result["plan"] is None
    assert result["plan_status"] == "source_access_required"
    get_sources.assert_not_awaited()


@pytest.mark.parametrize(
    ("service_name", "handler_name", "arguments"),
    [
        ("task_configuration", "task_get", {"task_id": 4}),
        ("task_result", "task_result", {"task_id": 4}),
    ],
)
async def test_task_reader_tools_redact_permission_and_database_errors(
    monkeypatch, service_name, handler_name, arguments
):
    import app.agent.toolset.tasks as task_tools
    import app.services.task_results as result_service

    async def denied(*args, **kwargs):
        raise PermissionError("PRIVATE_DB_SECRET_SENTINEL")

    async def unavailable(*args, **kwargs):
        raise RuntimeError("PRIVATE_DATABASE_URL_SENTINEL")

    handler = getattr(task_tools, handler_name)
    monkeypatch.setattr(result_service, service_name, denied)
    forbidden = await handler(**arguments)
    assert forbidden["code"] == "task_read_forbidden"
    assert "PRIVATE" not in str(forbidden)

    monkeypatch.setattr(result_service, service_name, unavailable)
    failed = await handler(**arguments)
    assert failed["code"] == "task_read_unconfirmed"
    assert "PRIVATE" not in str(failed)
