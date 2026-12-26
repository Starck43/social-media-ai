"""Synthetic mixed-scope publication, admission and history on the shared test schema."""

import json

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from starlette.datastructures import FormData

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.models import Platform, Source
from app.services.collection.intent import platform_collection
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.social.connector_authorizations import VerifiedTelegramResult, record_telegram_result
from app.services.task_execution_plans import _step_vk_required_methods, execution_plan_service
from app.services.task_source_eligibility import social_sources
from app.types import PlatformType, SourceType
from app.web.task_editor import _decode_editor_plan, social_plan
from tests.shared.connector_accounts import connector_actor, connector_data  # noqa: F401

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_mixed_scope_uses_one_telegram_resource_and_a_local_vk_filter(connector_data, monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "TELEGRAM_ACCOUNT_RUNTIME_ENABLED", True)
    monkeypatch.setattr(settings, "VK_SERVICE_KEY", "synthetic-service-key")
    methods = ["wall.get", "groups.getById", "users.get"]
    monkeypatch.setattr(settings, "VK_SERVICE_METHOD_GRANTS", methods)
    monkeypatch.setattr(settings, "VK_SERVICE_METHOD_SCOPES", {method: [] for method in methods})
    with (
        connector_actor(connector_data) as args,
        permission_scope(connector_data.users[0], member_grants=workspace_grants("manager")),
    ):
        _, grant = await record_telegram_result(
            **args,
            result=VerifiedTelegramResult(subject_id=90158, api_id=123, api_hash="SYNTHETIC", session="SYNTHETIC"),
        )
        identity = (args["tenant_id"], args["actor_id"], "manager")
        task = await task_service.create(CreateTask(title="P22-T158 synthetic"))
        async with async_session_maker() as session:
            platform = await session.scalar(select(Platform.id).where(Platform.platform_type == PlatformType.VK))
            vk = await Source.objects.create(
                session=session,
                platform_id=platform,
                source_type=SourceType.GROUP,
                external_id="club158",
                name="Synthetic VK",
                owner_user_id=args["actor_id"],
                tenant_id=args["tenant_id"],
                is_active=True,
                params={"mode": "auto"},
            )
            fields = [("platforms", "vk"), ("platforms", "telegram"), ("source_ids", str(vk.id))]
            with pytest.raises(ValueError, match="discovery_needs_phrases"):
                await social_plan(session, identity, FormData(fields), task_id=task.id)
            rows = []
            for text in ("one\ntwo", "three"):
                plan, sources = await social_plan(
                    session, identity, FormData([*fields, ("queries", text)]), task_id=task.id
                )
                assert len(sources) == 2
                anchor = next(s for s in sources if s["query_anchor"])
                rows.append(anchor["id"])
                assert anchor["pin"]["grant_id"] == grant["grant_id"]
                stored = await session.get(Source, anchor["id"])
                assert "query" not in stored.params and text not in stored.name
                assert stored.owner_user_id == identity[1] and stored.external_id.startswith(
                    f"discovery:{identity[1]}:{task.id}:"
                )
            assert rows[0] == rows[1]
            assert [s["id"] for s in await social_sources(session, identity)] == [vk.id]
            assert (
                await session.scalar(select(Source.id).where(Source.tenant_id == identity[0], Source.in_directory()))
                == vk.id
            )
            params = plan["steps"][0]["parameters"]
            assert params["search_platforms"] == ["telegram"]
            assert platform_collection(params, "vk")["discovery"] == {}
            assert platform_collection(params, "telegram")["discovery"]["queries"] == ["three"]
            saved = await execution_plan_service.publish(task.id, task.version, json.dumps(plan), session=session)
            admitted = await execution_plan_service.load_for_admission(task.id, saved.revision, session=session)
            assert "newsfeed.search" not in _step_vk_required_methods(admitted.plan.steps[0])
            decoded = _decode_editor_plan(await execution_plan_service._revision(session, task))
            assert decoded["source_ids"] == [vk.id] and decoded["queries"] == "three"
            assert decoded["platforms"] == ["vk", "telegram"]
            params["search_platforms"] = []
            with pytest.raises(ExecutionPlanError, match="resource_unavailable|invalid_step_parameters"):
                await execution_plan_service.preview(task.id, json.dumps(plan), session=session)
            await session.rollback()
