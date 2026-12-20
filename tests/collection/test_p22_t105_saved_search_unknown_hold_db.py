"""A saved VK SEARCH can outlive both its current plan and its unresolved run."""

import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import select, text

from app.agent.toolset.sources import preview_source_delete
from app.core.database import async_session_maker
from app.core.pii import encrypt_pii
from app.models import CollectedItem, Platform, Source
from app.models.planner import TaskPlanBinding, TaskPlanRevision, TaskRun, TaskTrigger
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.types import PlatformType, SourceType

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _seed(tenant, actor, task_id):
    """Only the old revision uses the saved anchor; the lookalike has no readers."""
    async with async_session_maker() as db, db.begin():
        vk = await db.scalar(select(Platform.id).filter_by(platform_type=PlatformType.VK))
        common = dict(tenant_id=tenant, owner_user_id=actor, platform_id=vk, is_active=True)
        searches = [
            Source(
                **common,
                name="Same search",
                source_type=SourceType.SEARCH,
                external_id=external_id,
                params={"query": "same synthetic phrase", "token_owner": actor},
            )
            for external_id in ("saved-original", "saved-control")
        ]
        replacement = Source(**common, name="Current wall", source_type=SourceType.GROUP, external_id="102")
        db.add_all([*searches, replacement])
        await db.flush()
        saved, control = searches
        task_key = {"tenant_id": tenant, "task_id": task_id}
        for revision, binding in ((1, saved), (2, replacement)):
            db.add(
                TaskPlanRevision(
                    **task_key,
                    revision=revision,
                    scheduled_principal_id=actor,
                    definition_encrypted=encrypt_pii("{}"),
                )
            )
            await db.flush()
            db.add(
                TaskPlanBinding(**task_key, revision=revision, name="vk", kind="social_source", source_id=binding.id)
            )
        selection = {"kind": "social_source", "resource_id": saved.id, "vk_access": {"mode": "api"}}
        run = TaskRun(
            **task_key,
            revision=1,
            manual_actor_id=actor,
            request_key="synthetic-unknown",
            fingerprint="a" * 64,
            effective_at=datetime(2031, 1, 1, tzinfo=timezone.utc),
            status="unknown",
            admitted_inputs_encrypted=encrypt_pii(json.dumps({"resources": [{"selection": selection}]})),
        )
        db.add_all((run, CollectedItem(tenant_id=tenant, source_id=saved.id, content_hash="a" * 64)))
        await db.flush()
        return saved.id, control.id, run.id


async def _records(tenant):
    """Compare all scoped persisted values, not just counts or names."""
    async with async_session_maker() as db, db.begin():
        await db.execute(text("SET TRANSACTION READ ONLY"))
        snapshot = {}
        for model in (Source, TaskPlanRevision, TaskPlanBinding, TaskTrigger, TaskRun, CollectedItem):
            table = model.__table__
            rows = select(table).where(table.c.tenant_id == tenant).order_by(*table.primary_key.columns)
            snapshot[model] = (await db.execute(rows)).mappings().all()
        return snapshot


async def _assert_previews(tenant, saved, control, expected_hold):
    before = await _records(tenant)
    assert not before[TaskTrigger]  # No schedule can explain the hold in either phase.
    assert (await preview_source_delete(saved))["code"] == expected_hold
    # An ordinary eligible preview on the lookalike proves the original was
    # selected by ID, not by phrase or a malformed admission blocking all sources.
    other = await preview_source_delete(control)
    assert other.get("source_id") == control and "confirmation" in other
    assert await _records(tenant) == before
    return before


async def test_saved_search_stays_protected_after_unknown_run_ends(workspace):
    tenant, actor = workspace.tenants[0].id, workspace.user.id
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic saved search rehearsal"))
        saved, control, run_id = await _seed(tenant, actor, task.id)
        assert saved != control
        before = await _assert_previews(tenant, saved, control, "source_in_task_plan")

        # A new transaction commits ONLY the fixture status. This is not a
        # worker settlement, an observed drain, or permission to switch writers.
        async with async_session_maker() as db, db.begin():
            run = await db.get(TaskRun, run_id)
            assert run.status == "unknown" and run.revision == 1
            run.status = "done"

        after = await _assert_previews(tenant, saved, control, "source_retained_evidence")
        (old_run,), (new_run,) = before.pop(TaskRun), after.pop(TaskRun)
        old_run, new_run = dict(old_run), dict(new_run)
        assert old_run.pop("status") == "unknown" and new_run.pop("status") == "done"
        for row in (old_run, new_run):
            row.pop("updated_at")
        assert old_run == new_run
        assert before == after
