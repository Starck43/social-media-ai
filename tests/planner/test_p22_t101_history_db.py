"""Retained v1 schedule history must not resolve a colliding native task."""

import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import IntegrityError

from app.agent.toolset import tasks, work_tasks
from app.api.v1.endpoints import tasks as api
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import PermissionDeniedError, get_current_user
from app.core.pii import encrypt_pii
from app.core.tenant_context import current_tenant_id
from app.models import Job, Source, TenantUser
from app.models.planner import LegacyTaskId, Task, TaskPlanRevision, TaskRun, TaskTrigger
from app.services.notifications.attention import schedule_destinations
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.legacy_migration import _agent_access_fingerprint, _agent_fingerprint, fingerprint
from app.services.task_digest_delivery import _bind_report, send_task_digest
from app.services.task_plans import read_saved_task_plan
from app.services.task_results import schedule_detail, task_configuration
from app.services.user.auth import get_authenticated_user
from app.services.workspace.task_surface import _mapped_task_ids
from app.tasks.maintenance import check_guards
from app.types import ActionType
from scripts.inspect_legacy_tasks import inventory
from scripts.migrations.agent_task import agent_task_sources
from scripts.migrations.schedule_transfer import _agent_source_ids, compatibility_writer
from scripts.rehearse_task_fence import _check_target
from tests.planner.test_p22_t85_agent_links_db import _private_app
from tests.shared.legacy_schedules import AgentTask
from tests.shared.legacy_task_creation import seed_legacy_mirror
from tests.shared.maintenance_storage import committed_contraction, observed_schedule_imports, observed_sql

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def history(workspace):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("explicit ID collision requires private t12_drill")
    async with async_session_maker() as db:
        await _check_target(db)
    with workspace.scope():
        native = await task_service.create(CreateTask(title="Unrelated private task"))
        async with async_session_maker() as db, db.begin():
            old = AgentTask(
                id=native.id,
                tenant_id=workspace.tenants[0].id,
                name="Retained schedule",
                job_type="collect",
                cron_expr="@once",
                is_active=False,
                last_status="ok",
            )
            db.add(old)
            await db.flush()
            mirror = await seed_legacy_mirror(db, old, owner_user_id=workspace.user.id)
            jobs = [
                Job(
                    tenant_id=old.tenant_id,
                    agent_task_id=old.id if count != 99 else None,
                    job_type="collect",
                    status="done",
                    run_at=datetime.now(timezone.utc),
                    result={"items": count, "provider_body": "PRIVATE"},
                )
                for count in (3, 5, 99)
            ]
            db.add_all(jobs)
            await db.flush()
        assert mirror.id != old.id
        yield old, mirror, jobs


async def _archive_simple(db, row, mirror):
    assert not row.is_active and not row.next_run_at
    links = await _agent_source_ids(db, row)
    assert not await db.scalar(select(Job.id).where(Job.status != "done"))
    alias = (
        await db.scalars(
            select(LegacyTaskId)
            .filter_by(
                tenant_id=row.tenant_id,
                legacy_namespace="agent",
                legacy_id=row.id,
            )
            .with_for_update()
        )
    ).one()
    assert alias.task_id == mirror.id and alias.source_fingerprint == _agent_fingerprint(row)
    original = alias.details
    assert type(original["attached"]) is bool and "execution_owner" not in original
    assert row.last_error is None and row.agent_scenario_id is None
    if original["attached"]:
        task = await db.get(Task, mirror.id, with_for_update=True)
        assert task.recurrence_source == "planner" and task.visibility == "private"
        assert task.assignee_id in (None, task.owner_user_id)
        assert alias.access_fingerprint == _agent_access_fingerprint(row, task.owner_user_id, links)
        assert row.job_type == "collect" and row.payload in (None, {}) and not links
        assert not row.launch_job_id and not await db.scalar(select(Job.id).where(Job.agent_task_id == row.id))
    elif row.payload:
        task = await db.get(Task, mirror.id, with_for_update=True)
        plan = read_saved_task_plan(row.payload)
        assert plan and plan.source_scope == "selected" and plan.platforms == ("vk",)
        assert row.job_type == "collect" and not plan.pipeline and not plan.scenario_id
        assert task.owner_user_id == task.assignee_id and task.visibility == "shared"
        assert alias.access_fingerprint == _agent_access_fingerprint(row, task.owner_user_id, links)
        assert sorted(plan.source_ids) == links == original["source_ids"]
        eligible = await db.scalars(
            select(Source.id)
            .where(Source.available_for_task_binding(row.tenant_id), Source.id.in_(links))
            .with_for_update(read=True)
        )
        assert sorted(eligible) == links
    else:
        assert row.payload in (None, {}) and not links
    assert row.updated_at == alias.source_updated_at
    alias.details = {
        **original,
        "retained_dates": {
            "created_at": row.created_at.isoformat(),
            "last_run_at": row.last_run_at.isoformat() if row.last_run_at else None,
        },
        "retained_result": {"last_status": row.last_status, "launch_job_id": row.launch_job_id},
    }
    if original["attached"]:
        binding = fingerprint(
            [
                row.tenant_id,
                row.id,
                task.id,
                task.owner_user_id,
                task.assignee_id,
                task.version,
                alias.source_fingerprint,
                alias.access_fingerprint,
                alias.source_updated_at,
                alias.details,
            ]
        )
        alias.details = {
            **alias.details,
            "retained_name": encrypt_pii(f"schedule-attachment:v1:{binding}:{row.name}"),
        }
    elif row.payload:
        binding = fingerprint(
            [
                row.tenant_id,
                row.id,
                task.id,
                task.owner_user_id,
                task.version,
                alias.source_fingerprint,
                alias.access_fingerprint,
                alias.source_updated_at,
                alias.details,
            ]
        )
        alias.details = {
            **alias.details,
            "retained_plan": encrypt_pii(f"schedule-plan:v1:{binding}:" + json.dumps([row.name, row.payload])),
        }
    else:
        alias.details = {
            **alias.details,
            "retained_name": encrypt_pii(
                f"schedule:v1:{row.tenant_id}:{row.id}:{mirror.id}:{alias.source_fingerprint}:{row.name}"
            ),
        }
    return alias, original


@asynccontextmanager
async def _park_history(old, mirror, *, seal=False, archive=True, extra=None):
    # A live job FK precludes the maintenance-only seal. Park FK targets
    # by OID, preserving the ordinary guard refusal for all writers.
    async with async_session_maker() as db, db.begin():
        await _check_target(db)
        assert await check_guards(db)
        await db.execute(text("SET LOCAL lock_timeout = '2s'"))
        await db.execute(
            text(
                "LOCK TABLE t12_drill.agent_tasks, t12_drill.agent_task_sources, t12_drill.jobs IN ACCESS EXCLUSIVE MODE"
            )
        )
        rows = (await db.scalars(select(AgentTask).order_by(AgentTask.id))).all()
        mirrors = {old.id: mirror, **(extra or {})}
        assert [row.id for row in rows] == sorted(mirrors)
        assert all(row.tenant_id == old.tenant_id for row in rows)
        receipts = []
        if archive:
            for row in rows:
                receipts.append(await _archive_simple(db, row, mirrors[row.id]))
        else:
            assert seal and not extra and not rows[0].is_active and rows[0].next_run_at is None
            assert not await db.scalar(select(Job.id))
        if seal:
            await db.execute(
                text(
                    "ALTER TABLE t12_drill.jobs ADD CONSTRAINT t101_jobs_without_schedules CHECK (agent_task_id IS NULL)"
                )
            )
        await db.execute(text("CREATE SCHEMA t101_hold"))
        await db.execute(text("ALTER TABLE t12_drill.agent_task_sources SET SCHEMA t101_hold"))
        await db.execute(text("ALTER TABLE t12_drill.agent_tasks SET SCHEMA t101_hold"))
    try:
        async with async_session_maker() as db:
            if seal:
                assert not await check_guards(db)
            else:
                with pytest.raises(RuntimeError, match="maintenance guard missing"):
                    await check_guards(db)
        yield
    finally:
        async with async_session_maker() as db, db.begin():
            await _check_target(db)
            await db.execute(text("SET LOCAL lock_timeout = '2s'"))
            await db.execute(text("ALTER TABLE t101_hold.agent_tasks SET SCHEMA t12_drill"))
            await db.execute(text("ALTER TABLE t101_hold.agent_task_sources SET SCHEMA t12_drill"))
            await db.execute(text("DROP SCHEMA t101_hold"))
            for alias, original in receipts:
                await db.execute(update(LegacyTaskId).where(LegacyTaskId.id == alias.id).values(details=original))
            if seal:
                await db.execute(text("ALTER TABLE t12_drill.jobs DROP CONSTRAINT t101_jobs_without_schedules"))
            assert await check_guards(db)


async def test_old_job_and_configuration_survive_parking(history, workspace):
    old, mirror, (first, latest, unrelated) = history
    app = FastAPI()

    @app.middleware("http")
    async def authenticated(request, call_next):
        request.state.api_user = get_current_user()
        request.state.tenant_id = current_tenant_id()
        return await call_next(request)

    app.dependency_overrides[get_authenticated_user] = get_current_user
    app.include_router(api.router, prefix="/api/v1/tasks")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:

        async def read():
            definition = await tasks.task_get(old.id)
            result = await tasks.task_result(old.id, job_id=first.id)
            assert definition["name"] == old.name and definition["id"] == old.id
            assert definition["task_url"] == f"/web/tasks/legacy/agent/{old.id}"
            assert result["task"] == definition and result["status"] == "ok"
            assert result["counts"] == {"items": 3} and "PRIVATE" not in str(result)
            assert result["job_id"] == first.id and result["task_id"] == old.id
            assert (await tasks.task_result(old.id))["job_id"] == latest.id
            assert (await tasks.task_result(old.id, job_id=unrelated.id))["code"] == "task_not_found"
            response = await client.get(f"/api/v1/tasks/{old.id}/result?job_id={first.id}")
            assert response.status_code == 200 and response.json() == result
            detail = await client.get(f"/api/v1/tasks/{old.id}")
            assert detail.status_code == 200
            assert detail.json() == api._task_response(old).model_dump(mode="json")
            return result

        before = await read()
        async with _park_history(old, mirror):
            assert await read() == before
        assert await read() == before
        with workspace.scope(1):
            assert (await tasks.task_result(old.id, job_id=first.id))["code"] == "task_not_found"


@pytest.mark.parametrize("token", ["plaintext", "foreign"])
async def test_archived_title_rejects_invalid_or_unrelated_ciphertext(history, token):
    old, mirror, jobs = history
    async with async_session_maker() as db, db.begin():
        await db.execute(delete(Job).where(Job.id.in_([job.id for job in jobs])))
    if token == "foreign":
        token = encrypt_pii("schedule:v1:0:0:0:wrong:foreign")
    async with _park_history(old, mirror, seal=True):
        async with async_session_maker() as db, db.begin():
            alias = await db.scalar(select(LegacyTaskId).filter_by(task_id=mirror.id))
            assert old.name not in str(alias.details)
            alias.details = {**alias.details, "retained_name": token}
        assert await api.list_tasks(1, 0) == []
        assert (await tasks.task_get(old.id))["code"] == "task_not_found"


async def test_archived_title_drift(history):
    old, mirror, jobs = history
    async with async_session_maker() as db, db.begin():
        await db.execute(delete(Job).where(Job.id.in_([job.id for job in jobs])))
    before = await api.get_task(old.id)
    async with _park_history(old, mirror, seal=True):
        async with async_session_maker() as db, db.begin():
            task = await db.get(Task, mirror.id)
            task.title_encrypted = "Changed after parking"
        assert await api.get_task(old.id) == before
        assert await api.list_tasks(1, 0) == [before]
        assert (await tasks.task_result(old.id))["task"]["name"] == old.name
        assert (await tasks.task_list())[0]["name"] == old.name
    assert await api.get_task(old.id) == before


async def test_pruned_launch_preserves_only_the_issued_id(history):
    old, mirror, (first, _, _) = history
    async with async_session_maker() as db, db.begin():
        row = await db.get(AgentTask, old.id)
        row.launch_job_id = first.id
        await db.delete(await db.get(Job, first.id))
        await db.flush()
        await compatibility_writer.refresh_agent(db, row)
    before = await tasks.task_result(old.id, job_id=first.id)
    assert before["coverage"] == "not_available" and before["job_id"] == first.id
    assert before["counts"] == {} and before["analyses"] == []
    async with _park_history(old, mirror):
        assert await tasks.task_result(old.id, job_id=first.id) == before
    assert await tasks.task_result(old.id, job_id=first.id) == before


@pytest.mark.parametrize("condition", ["restricted", "unresolved", "hidden", "deleted", "revoked"])
async def test_old_row_cannot_bypass_current_visibility(history, workspace, condition):
    old, mirror, (first, _, _) = history
    async with async_session_maker() as db, db.begin():
        if condition in ("restricted", "unresolved"):
            await db.execute(
                update(LegacyTaskId)
                .where(LegacyTaskId.task_id == mirror.id)
                .values(
                    task_id=None,
                    resolution=condition,
                )
            )
        elif condition == "revoked":
            await db.execute(
                update(TenantUser)
                .filter_by(
                    tenant_id=old.tenant_id,
                    user_id=workspace.user.id,
                )
                .values(role_id=workspace.viewer_role)
            )
        elif condition == "deleted":
            await db.execute(update(Task).where(Task.id == mirror.id).values(deleted_at=datetime.now(timezone.utc)))
        else:
            await db.execute(
                update(Task)
                .where(Task.id == mirror.id)
                .values(
                    visibility="private",
                    owner_user_id=workspace.other_user.id,
                    assignee_id=None,
                )
            )
    assert (await tasks.task_result(old.id, job_id=first.id)).get("code") == "task_not_found"
    assert (await tasks.task_get(old.id)).get("code") == "task_not_found"
    assert await tasks.task_list() == []
    assert await api.list_tasks(1, 0) == []
    with pytest.raises(api.HTTPException) as denied:
        await api.get_task(old.id)
    assert denied.value.status_code == 404


async def test_no_alias_keeps_issued_history_without_native_permissions(history, workspace):
    old, mirror, (first, _, _) = history
    async with async_session_maker() as db, db.begin():
        await db.execute(delete(LegacyTaskId).where(LegacyTaskId.task_id == mirror.id))
        row = await db.get(AgentTask, old.id)
        row.payload = {"task_plan": {"source_scope": "all", "version": 1}, "diagnostic": "PRIVATE"}
    with workspace.scope(grants=frozenset({("agenttask", ActionType.VIEW)})):
        result = await tasks.task_result(old.id, job_id=first.id)
        assert result["counts"] == {"items": 3} and result["analyses"] == []
        assert "PRIVATE" not in str(result)
        assert result["task"] == await tasks.task_get(old.id)
        assert result["task"]["plan"] is None


async def test_native_run_job_with_conflicting_schedule_id_is_not_an_old_result(history, workspace):
    old, mirror, (_, latest, _) = history
    async with async_session_maker() as db, db.begin():
        db.add(TaskPlanRevision(tenant_id=old.tenant_id, task_id=mirror.id, revision=1, definition_encrypted="fixture"))
        await db.flush()
        run = TaskRun(
            tenant_id=old.tenant_id,
            task_id=mirror.id,
            revision=1,
            manual_actor_id=workspace.user.id,
            request_key="history",
            fingerprint="fixture",
            effective_at=datetime.now(timezone.utc),
            status="done",
            admitted_inputs_encrypted="fixture",
        )
        db.add(run)
        await db.flush()
        mixed = Job(
            tenant_id=old.tenant_id,
            agent_task_id=old.id,
            task_run_id=run.id,
            job_type="task.execute",
            status="done",
            run_at=run.effective_at,
            result={
                "items": 41,
                "pipeline": {"stages": {"digest": {"state": "completed", "result": {"text": "Native only"}}}},
                "task_digest_delivery": {"run_id": 17, "generation": "native"},
            },
        )
        db.add(mixed)
        await db.flush()
    assert (await tasks.task_result(old.id, job_id=mixed.id)).get("code") == "task_not_found"
    assert (await tasks.task_result(old.id))["job_id"] == latest.id
    with observed_schedule_imports() as imports, pytest.raises(ValueError, match="Retained task run unavailable"):
        await _bind_report(old.id, mixed.id)
    assert imports == []


@pytest.mark.parametrize("receipt", [None, {"last_status": "ok", "launch_job_id": True}])
async def test_invalid_archived_receipt_does_not_restore_the_old_reader(history, receipt):
    old, mirror, _ = history
    async with async_session_maker() as db, db.begin():
        alias = await db.scalar(select(LegacyTaskId).filter_by(task_id=mirror.id))
        alias.details = {**alias.details, "retained_result": receipt}
    assert (await tasks.task_get(old.id)).get("code") == "task_not_found"
    assert (await tasks.task_result(old.id)).get("code") == "task_not_found"


async def test_pruned_receipt_cannot_substitute_an_unrelated_live_job(history):
    old, _, (_, _, foreign) = history
    async with async_session_maker() as db, db.begin():
        row = await db.get(AgentTask, old.id)
        row.launch_job_id = foreign.id
    assert (await tasks.task_result(old.id, job_id=foreign.id)).get("code") == "task_not_found"


def _selected_plan(source_id):
    return {
        "task_plan": {
            "version": 1,
            "goal": "Find recent public updates",
            "platforms": ["vk"],
            "source_scope": "selected",
            "source_ids": [source_id],
            "collection": {"limit": 20, "queries": ["public update"]},
            "window": {"type": "rolling", "days": 14},
            "trigger": {"type": "once"},
        },
        "diagnostic": "PRIVATE",
    }


async def test_frozen_selected_plan_without_old_tables(history, workspace, vk_sources):
    from app.types import SourceType

    old, mirror, jobs = history
    local, foreign = vk_sources
    async with async_session_maker() as db, db.begin():
        await db.execute(delete(Job).where(Job.id.in_([job.id for job in jobs])))
        row = await db.get(AgentTask, old.id)
        other = Source(
            tenant_id=old.tenant_id,
            platform_id=(await db.get(Source, local)).platform_id,
            name="Additional group",
            external_id="102",
            source_type=SourceType.GROUP,
            is_active=True,
        )
        db.add(other)
        await db.flush()
        payload = _selected_plan(local)
        payload["task_plan"]["source_ids"] = [other.id, local]
        row.payload = payload
        await db.execute(
            agent_task_sources.insert(), [{"agent_task_id": old.id, "source_id": sid} for sid in (local, other.id)]
        )
        await db.flush()
        await compatibility_writer.refresh_agent(db, row)

    async def read():
        detail = await api.get_task(old.id)
        assert detail.payload == payload
        assert await api.list_tasks(1, 0) == [detail]
        assert await api.list_tasks(1, 1) == []
        definition = await tasks.task_get(old.id)
        assert definition["plan_status"] == "available" and definition["plan"]["source_ids"] == [other.id, local]
        result = await tasks.task_result(old.id)
        assert result["task"] == definition and "PRIVATE" not in str(result)
        return detail, result, await tasks.task_list()

    async def denied():
        with pytest.raises(api.HTTPException) as exc:
            await api.get_task(old.id)
        assert exc.value.status_code == 404 and await api.list_tasks(1, 0) == []
        assert (await tasks.task_get(old.id))["code"] == "task_not_found"
        assert (await tasks.task_result(old.id))["code"] == "task_not_found"
        assert await tasks.task_list() == []

    async def change(statement):
        async with async_session_maker() as db, db.begin():
            await db.execute(statement)

    before = await read()
    report = await inventory(old.tenant_id)
    async with _park_history(old, mirror, seal=True):
        with observed_schedule_imports(managers=True) as imports:
            assert await read() == before
        assert not imports
        with workspace.scope(1):
            await denied()
        with workspace.scope(grants=frozenset({("agenttask", ActionType.VIEW), ("plannertask", ActionType.VIEW)})):
            await denied()
        membership = update(TenantUser).filter_by(tenant_id=old.tenant_id, user_id=workspace.user.id)
        await change(membership.values(is_active=False))
        await denied()
        await change(membership.values(is_active=True))
        source = update(Source).filter_by(id=local)
        await change(source.values(is_active=False))
        await denied()
        await change(source.values(is_active=True))
        async with async_session_maker() as db:
            target = await db.get(Task, mirror.id)
            alias = await db.scalar(select(LegacyTaskId).filter_by(task_id=mirror.id))
        task = update(Task).filter_by(id=mirror.id)
        await change(task.values(owner_user_id=workspace.other_user.id, assignee_id=workspace.other_user.id))
        await denied()
        await change(
            task.values(owner_user_id=target.owner_user_id, assignee_id=target.assignee_id, version=target.version + 1)
        )
        await denied()
        await change(task.values(version=target.version))
        assert all(value not in str(alias.details) for value in (old.name, "PRIVATE", "public update"))
        mapping = update(LegacyTaskId).filter_by(id=alias.id)
        for patch in ({"retained_plan": "invalid"}, {"source_ids": [foreign]}, {"cron_expr": "@daily"}):
            await change(mapping.values(details={**alias.details, **patch}))
            await denied()
        stripped = {**alias.details, "source_ids": [], "payload_keys": []}
        del stripped["retained_plan"]
        await change(mapping.values(details=stripped))
        await denied()
        await change(mapping.values(details=alias.details, source_fingerprint="a" * 64))
        await denied()
        await change(mapping.values(source_fingerprint=alias.source_fingerprint))
        assert await read() == before
    assert await read() == before
    assert await inventory(old.tenant_id) == report


async def test_frozen_selected_plan_filters_before_offset_across_batches(history, workspace, vk_sources):
    old, mirror, jobs = history
    local, _ = vk_sources
    extra = {}
    async with async_session_maker() as db, db.begin():
        await db.execute(delete(Job).where(Job.id.in_([job.id for job in jobs])))
        for index in range(1, 51):
            row = AgentTask(
                id=old.id + index,
                tenant_id=old.tenant_id,
                name=f"Selected {index}",
                cron_expr="@once",
                job_type="collect",
                is_active=False,
                payload=_selected_plan(local),
            )
            db.add(row)
            await db.flush()
            await db.execute(agent_task_sources.insert().values(agent_task_id=row.id, source_id=local))
            extra[row.id] = await seed_legacy_mirror(db, row, owner_user_id=workspace.user.id)
    before = await api.list_tasks(51, 0)
    assert len(before) == 51 and before[-1].id == old.id + 50
    async with _park_history(old, mirror, seal=True, extra=extra):
        assert await api.list_tasks(51, 0) == before
        async with async_session_maker() as db, db.begin():
            first = await db.scalar(select(LegacyTaskId).filter_by(task_id=extra[old.id + 1].id))
            first.details = {**first.details, "retained_plan": "invalid"}
        assert await api.list_tasks(1, 49) == [before[-1]]
        assert await api.list_tasks(1, 50) == []
        assert [item["id"] for item in await tasks.task_list()] == [item.id for item in before if item.id != old.id + 1]
    assert await api.list_tasks(51, 0) == before


async def test_legacy_definition_rechecks_plan_and_role_before_projecting(history, workspace):
    old, _, _ = history
    async with async_session_maker() as db, db.begin():
        row = await db.get(AgentTask, old.id)
        row.payload = _selected_plan(7)
    definition = await tasks.task_get(old.id)
    assert definition["plan_status"] == "scope_changed" and definition["plan"] is None
    assert "PRIVATE" not in str(definition)
    with workspace.scope(grants=frozenset({("agenttask", ActionType.VIEW)})):
        assert (await tasks.task_get(old.id))["code"] == "task_not_found"
    with workspace.scope(grants=frozenset({("agenttask", ActionType.VIEW), ("plannertask", ActionType.VIEW)})):
        limited = await tasks.task_result(old.id)
        assert limited["task"]["plan_status"] == "source_access_required"
        assert limited["counts"] == {"items": 5} and limited["analyses"] == []
        assert "PRIVATE" not in str(limited)


@pytest.mark.parametrize("key", [True, 1.0, "1", None, 0, -1, 2**31])
async def test_report_ids_rejected_before_lookup_or_authorization_queries(workspace, key):
    with workspace.scope(), observed_sql() as statements:
        for read in (send_task_digest, _bind_report):
            for ids in ((key, 1), (1, key)):
                with pytest.raises(ValueError, match="Persisted task and run IDs required"):
                    await read(*ids)
        assert statements == []


@pytest.mark.parametrize("case", ["foreign", "mismatch", "pending", "incomplete", "malformed", "undated", "reversed"])
async def test_unavailable_report_never_resolves_a_schedule(history, workspace, case):
    old, mirror, (first, _, _) = history
    async with async_session_maker() as db, db.begin():
        job = await db.get(Job, first.id)
        if case == "pending":
            job.status = "pending"
        if case == "malformed":
            job.result = {"pipeline": {"stages": ["digest"]}}
        elif case != "incomplete":
            report = {"text": "Private", "report_start": "2026-10-01", "report_end": "2026-10-07"}
            if case == "undated":
                del report["report_end"]
            if case == "reversed":
                report["report_start"] = "2026-10-08"
            job.result = {"pipeline": {"stages": {"digest": {"state": "completed", "result": report}}}}
    missing = (
        "Retained task run unavailable"
        if case in ("foreign", "mismatch", "pending")
        else "Generated task digest unavailable"
    )
    with workspace.scope(int(case == "foreign")), observed_sql() as statements, observed_schedule_imports() as imports:
        with pytest.raises(ValueError, match=missing):
            await _bind_report(mirror.id if case == "mismatch" else old.id, first.id)
    assert any("FROM t12_drill.jobs" in sql and "FOR UPDATE" in sql for sql in statements)
    assert not any(
        "FROM t12_drill.agent_tasks" in sql or "INSERT INTO t12_drill.digest_runs" in sql for sql in statements
    )
    assert imports == []


@pytest.mark.parametrize("status", ["done", "failed"])
async def test_exact_terminal_job_reuses_its_report_receipt(history, status):
    old, _, (first, _, _) = history
    reference = {"run_id": 17, "generation": "issued"}
    async with async_session_maker() as db, db.begin():
        job = await db.get(Job, first.id)
        job.status = status
        job.result = {
            "pipeline": {"stages": {"digest": {"state": "completed", "result": {"text": "Issued"}}}},
            "task_digest_delivery": reference,
        }
    with observed_sql() as statements:
        assert await _bind_report(old.id, first.id) == reference
    assert "FOR UPDATE" in statements[0] and "FROM t12_drill.jobs" in statements[0]
    (lookup,) = [i for i, sql in enumerate(statements) if "FROM t12_drill.agent_tasks" in sql]
    assert any("pg_trigger" in sql for sql in statements[1:lookup])
    assert "payload" not in statements[lookup]
    assert not any("INSERT" in sql for sql in statements)


@pytest.mark.parametrize(
    "receipt",
    [
        None,
        {"run_id": True, "generation": "issued"},
        {"run_id": 2**31, "generation": "issued"},
        {"run_id": 17, "generation": " "},
        {"run_id": 17, "generation": "issued", "extra": 1},
    ],
)
async def test_damaged_report_receipt_never_resolves_or_rebuilds(history, receipt):
    old, _, (first, _, _) = history
    report = {"text": "Private", "report_start": "2026-10-01", "report_end": "2026-10-07"}
    async with async_session_maker() as db, db.begin():
        job = await db.get(Job, first.id)
        job.result = {
            "pipeline": {"stages": {"digest": {"state": "completed", "result": report}}},
            "task_digest_delivery": receipt,
        }
    with observed_sql() as queries, observed_schedule_imports() as imports:
        with pytest.raises(ValueError, match="Task digest receipt requires review"):
            await _bind_report(old.id, first.id)
    assert imports == []
    assert not any(
        "FROM t12_drill.agent_tasks" in sql or "INSERT" in sql or "UPDATE t12_drill.jobs" in sql for sql in queries
    )
    async with async_session_maker() as db:
        assert (await db.get(Job, first.id)).result["task_digest_delivery"] == receipt


async def test_missing_report_after_committed_contraction(workspace):
    if not os.environ.get("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires the named disposable clone for committed removal")
    with workspace.scope():
        async with committed_contraction():
            with observed_schedule_imports() as imports, observed_sql() as statements:
                with pytest.raises(ValueError, match="Retained task run unavailable"):
                    await _bind_report(2**31 - 1, 2**31 - 1)
            assert any("FOR UPDATE" in sql for sql in statements)
            assert imports == []
            assert not any("INSERT" in sql for sql in statements)


@pytest.mark.parametrize("key", [True, 1.0, "1", None, 0, -1, 2**31])
async def test_invalid_schedule_id_never_reaches_sql(history, key):
    old, _, _ = history
    with observed_sql() as statements:
        assert await schedule_detail(key) is None
        assert statements == []
        assert (await schedule_detail(old.id)).name == old.name
        assert any("legacy_task_ids" in sql and "FOR SHARE" in sql for sql in statements)


@pytest.fixture
async def chat_plan(history, workspace, vk_sources):
    """P8-T39 used pre-mapping grants. Exercise the real source relationship and scope."""
    old, mirror, _ = history
    local, _ = vk_sources
    payload = _selected_plan(local)
    payload["task_plan"].update(scenario_id=12, api_token="PRIVATE_TOKEN_SENTINEL")
    payload["provider_token"] = "SECRET_SENTINEL"
    async with async_session_maker() as db, db.begin():
        await db.execute(delete(LegacyTaskId).where(LegacyTaskId.task_id == mirror.id))
        row = await db.get(AgentTask, old.id)
        row.job_type = "analyze"
        row.payload = payload
        await db.execute(agent_task_sources.insert().values(agent_task_id=old.id, source_id=local))
    grants = frozenset((model, ActionType.VIEW) for model in ("agenttask", "source", "agentscenario"))
    with workspace.scope(grants=grants):
        yield old.id


async def test_task_configuration_denial_happens_before_any_query(chat_plan, workspace):
    with workspace.scope(grants=frozenset()), observed_sql() as statements:
        with pytest.raises(PermissionDeniedError):
            await task_configuration(chat_plan)
        assert statements == []


async def test_task_configuration_returns_canonical_plan_without_raw_payload(chat_plan, vk_sources):
    with observed_sql() as statements:
        result = await task_configuration(chat_plan)
    assert any("JOIN t12_drill.agent_task_sources" in sql for sql in statements)
    assert result["plan_status"] == "available"
    assert result["plan"]["goal"] == "Find recent public updates"
    assert result["plan"]["source_ids"] == [vk_sources[0]]
    assert result["plan"]["window"] == {"type": "rolling", "days": 14}
    assert result["plan"]["scenario_id"] == 12
    assert "PRIVATE_TOKEN_SENTINEL" not in str(result)
    assert "SECRET_SENTINEL" not in str(result)
    assert "api_token" not in str(result)


async def test_task_configuration_hides_stale_selected_scope(chat_plan, vk_sources):
    async with async_session_maker() as db, db.begin():
        row = await db.get(AgentTask, chat_plan)
        row.payload = {**row.payload, "task_plan": {**row.payload["task_plan"], "source_ids": [vk_sources[1]]}}
    result = await task_configuration(chat_plan)
    assert result["plan"] is None
    assert result["plan_status"] == "scope_changed"


async def test_task_configuration_hides_source_scope_without_source_view(chat_plan, workspace):
    grants = frozenset({("agenttask", ActionType.VIEW), ("agentscenario", ActionType.VIEW)})
    with workspace.scope(grants=grants), observed_sql() as statements:
        result = await task_configuration(chat_plan)
    assert result["plan"] is None
    assert result["plan_status"] == "source_access_required"
    assert not any("JOIN t12_drill.agent_task_sources" in sql for sql in statements)


async def test_unmapped_nonpositive_id_cannot_consume_a_live_page(history):
    old, _, _ = history
    async with async_session_maker() as db, db.begin():
        db.add(AgentTask(id=-1, tenant_id=old.tenant_id, name="Invalid", job_type="collect", cron_expr="@once"))
    assert await api.list_tasks(1, 0) == [api._task_response(old)]
    assert [item["id"] for item in await tasks.task_list()] == [old.id]


async def test_sealed_schedule_list_and_rollback(history, workspace):
    old, mirror, jobs = history
    async with async_session_maker() as db, db.begin():
        await db.execute(delete(Job).where(Job.id.in_([job.id for job in jobs])))
    before = await tasks.task_list()
    assert [item["id"] for item in before] == [old.id]
    assert before[0]["task_url"] == f"/web/tasks/legacy/agent/{old.id}"
    async with _park_history(old, mirror, seal=True):
        with observed_schedule_imports() as imports:
            assert await tasks.task_list() == before
            assert await api.list_tasks(1, 0) == [api._task_response(old)]
            assert await api.list_tasks(1, 1) == []
            # The visible canonical target has no issued schedule of its own.
            assert (await tasks.task_get(mirror.id))["code"] == "task_not_found"
            with pytest.raises(api.HTTPException) as missing:
                await api.get_task(mirror.id)
            assert missing.value.status_code == 404
            with workspace.scope(1):
                assert await tasks.task_list() == []
        assert imports == []
    assert await tasks.task_list() == before


async def test_schedule_id_boundary_through_committed_contraction(workspace):
    if not os.environ.get("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires the named disposable clone for committed removal")
    with workspace.scope():
        target = await task_service.create(CreateTask(title="Edited canonical title"))
        tenant = current_tenant_id()
        now = datetime.now(timezone.utc)
        last = 2**31 - 1
        async with async_session_maker() as db, db.begin():
            (await db.get(Task, target.id)).recurrence_source = "legacy_agent"
            # Both aliases fit the bigint mapping. Only one fits the original schedule key.
            for key in (last, last + 1):
                digest = fingerprint([tenant, key])
                db.add(
                    LegacyTaskId(
                        tenant_id=tenant,
                        legacy_namespace="agent",
                        legacy_id=key,
                        task_id=target.id,
                        source_fingerprint=digest,
                        source_updated_at=now,
                        details={
                            "source_table": "agent_tasks",
                            "attached": False,
                            "job_type": "collect",
                            "cron_expr": "@once",
                            "is_active": False,
                            "next_run_at": None,
                            "agent_scenario_id": None,
                            "payload_keys": [],
                            "source_ids": [],
                            "retained_dates": {"created_at": now.isoformat(), "last_run_at": None},
                            "retained_result": {"last_status": "ok", "launch_job_id": None},
                            "retained_name": encrypt_pii(
                                f"schedule:v1:{tenant}:{key}:{target.id}:{digest}:Issued {key}"
                            ),
                        },
                    )
                )

        async def check_details():
            detail = await api.get_task(last)
            assert detail.name == f"Issued {last}" and detail.id == last
            assert (await tasks.task_result(last))["task"]["name"] == detail.name
            assert (await tasks.task_get(last + 1))["code"] == "task_not_found"
            with pytest.raises(api.HTTPException) as missing:
                await api.get_task(last + 1)
            assert missing.value.status_code == 404
            return detail

        before = await check_details()
        assert await tasks.task_list() == []
        async with committed_contraction():
            assert await check_details() == before
            assert await api.list_tasks(2, 0) == [before]
            assert await api.list_tasks(1, 1) == []
            assert [item["id"] for item in await tasks.task_list()] == [last]
            with workspace.scope(1):
                assert await tasks.task_list() == []
                assert (await tasks.task_get(last))["code"] == "task_not_found"
        assert await check_details() == before
        assert await tasks.task_list() == []


async def test_hidden_schedule_does_not_consume_page(history):
    old, mirror, _ = history
    async with async_session_maker() as db, db.begin():
        await db.execute(update(Task).where(Task.id == mirror.id).values(deleted_at=datetime.now(timezone.utc)))
        for index in (2, 1):
            db.add(
                AgentTask(
                    id=old.id + index,
                    tenant_id=old.tenant_id,
                    name=f"Visible {index}",
                    job_type="collect",
                    cron_expr="@once",
                    is_active=False,
                )
            )
    assert [r["id"] for r in await tasks.task_list()] == [old.id + 1, old.id + 2]
    for offset in (0, 1):
        assert [r.id for r in await api.list_tasks(1, offset)] == [old.id + offset + 1]


@pytest.mark.parametrize(
    "state",
    [
        "mapped",
        "transferred",
        "missing",
        "tombstone",
        "malformed",
        "restricted",
        "hidden",
        "deleted",
        "revoked",
        "demoted",
    ],
)
async def test_retired_writes_during_parking(history, workspace, state):
    old, mirror, jobs = history
    async with async_session_maker() as db, db.begin():
        await db.execute(delete(Job).where(Job.id.in_([job.id for job in jobs])))
        alias = await db.scalar(select(LegacyTaskId).filter_by(task_id=mirror.id))
        if state == "transferred":
            alias.details = {**alias.details, "execution_owner": "task_trigger"}
        elif state == "missing":
            await db.delete(alias)
        elif state == "tombstone":
            alias.details = {"deleted": True, "execution_owner": "task_trigger"}
        elif state == "malformed":
            alias.details = ["invalid"]
        elif state == "restricted":
            alias.resolution, alias.task_id = "restricted", None
        elif state == "hidden":
            await db.execute(
                update(Task)
                .filter_by(id=mirror.id)
                .values(visibility="private", owner_user_id=workspace.other_user.id, assignee_id=None)
            )
        elif state == "deleted":
            await db.execute(update(Task).filter_by(id=mirror.id).values(deleted_at=datetime.now(timezone.utc)))
        elif state in ("revoked", "demoted"):
            change = {"is_active": False} if state == "revoked" else {"role_id": workspace.viewer_role}
            await db.execute(
                update(TenantUser).filter_by(tenant_id=old.tenant_id, user_id=workspace.user.id).values(**change)
            )

    async def snapshot():
        async with async_session_maker() as db:
            assert not await db.scalar(select(Job.id)) and not await db.scalar(select(TaskRun.id))
            assert not await db.scalar(select(TaskTrigger.id))
            cards = (
                await db.execute(select(Task.id, Task.version, Task.deleted_at, Task.paused_at).order_by(Task.id))
            ).all()
            mapping = (
                await db.execute(
                    select(LegacyTaskId.task_id, LegacyTaskId.resolution, LegacyTaskId.details).filter_by(id=alias.id)
                )
            ).one_or_none()
            return cards, mapping

    resolver = f"/api/v2/tasks/legacy/agent/{old.id}"
    card = "/api/v2/tasks/{task_id}"

    async def check(code):
        for method, suffix, commands in (
            ("PATCH", "", [f"PATCH {card}"]),
            ("PATCH", "/pause?resume=true", [f"POST {card}/schedule"]),
            ("DELETE", "", [f"POST {card}/delete/preview", f"POST {card}/delete"]),
            ("POST", "/run", [f"POST {card}/runs"]),
        ):
            response = await client.request(method, f"/api/v1/tasks/{old.id}{suffix}")
            assert "location" not in response.headers
            if code is None:
                assert response.status_code == 404 and response.json() == {"detail": "Task not found"}
            else:
                assert response.status_code == 409
                assert response.json() == {"detail": {"code": code, "resolve": resolver, "after_resolution": commands}}

    before = await snapshot()
    report = await inventory(old.tenant_id)
    codes = {"mapped": "legacy_write_retired", "transferred": "execution_transferred"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=await _private_app(), raise_app_exceptions=False), base_url="http://test"
    ) as client:
        if state in codes or state == "missing":
            await check(codes.get(state, "legacy_write_retired"))
        async with _park_history(old, mirror, seal=True, archive=False):
            with observed_schedule_imports(managers=True) as imports:
                await check(codes.get(state))
            assert not imports
            if state in codes:
                assert (await client.get(resolver)).json()["task"]["id"] == mirror.id != old.id
                with workspace.scope(1):
                    await check(None)
            assert await snapshot() == before
        if state in codes or state == "missing":
            await check(codes.get(state, "legacy_write_retired"))
    assert await snapshot() == before
    assert await inventory(old.tenant_id) == report


async def _issued_targets(old_id, target, *, original_only=False):
    url = f"/web/tasks/legacy/agent/{old_id}"
    result = await work_tasks.work_task_resolve_legacy("agent", old_id)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=await _private_app()), base_url="http://test"
    ) as client:
        response = await client.get(url)
        api_target = await client.get(f"/api/v2/tasks/legacy/agent/{old_id}")
    assert "no-store" in response.headers["cache-control"]
    async with async_session_maker() as db:
        identity = await task_service.action_actor(db, ActionType.VIEW, member_channel="web")
        destinations = await schedule_destinations(db, identity, {old_id})
    if target is None:
        assert result["code"] == "work_task_unavailable" and api_target.status_code == 404
        assert response.status_code == 303 and response.headers["location"] == "/web/tasks"
        assert destinations == ({old_id: url} if original_only else {})
    else:
        assert api_target.status_code == 200 and api_target.json() == result
        assert result["namespace"] == "agent" and result["legacy_id"] == old_id
        assert (result["task"]["id"], result["task"]["title"]) == target
        assert response.status_code == 302 and response.headers["location"] == f"/web/tasks/{target[0]}"
        assert destinations == {old_id: response.headers["location"]}


@pytest.mark.parametrize("details", [None, {"deleted": False}])
async def test_issued_targets_allow_metadata_free_and_explicitly_live_mappings(history, details):
    old, mirror, _ = history
    async with async_session_maker() as db, db.begin():
        alias = await db.scalar(select(LegacyTaskId).filter_by(task_id=mirror.id))
        alias.details = details
        db.add(
            LegacyTaskId(
                tenant_id=old.tenant_id,
                legacy_namespace="planner",
                legacy_id=old.id,
                task_id=old.id,
                details=details,
            )
        )
    async with async_session_maker() as db:
        assert await _mapped_task_ids(db, "planner", [old.id]) == {old.id: old.id}
    await _issued_targets(old.id, (mirror.id, old.name))
    assert (await tasks.task_get(old.id))["name"] == old.name
    assert [item.name for item in await api.list_tasks(1, 0)] == [old.name]


@pytest.mark.parametrize("details", [{"deleted": True}, {"deleted": 0}, ["malformed"]])
async def test_contradictory_issued_targets_never_reopen_history(history, details):
    old, mirror, jobs = history
    async with async_session_maker() as db, db.begin():
        await db.execute(delete(Job).where(Job.id.in_([job.id for job in jobs])))
        alias = await db.scalar(select(LegacyTaskId).filter_by(task_id=mirror.id))
        alias.details = details
        db.add(
            LegacyTaskId(
                tenant_id=old.tenant_id,
                legacy_namespace="planner",
                legacy_id=old.id,
                task_id=mirror.id,
                details=details,
            )
        )

    async def denied():
        async with async_session_maker() as db:
            calendar = await _mapped_task_ids(db, "planner", [old.id])
        assert await tasks.task_list() == [] and await api.list_tasks(1, 0) == []
        assert (await tasks.task_get(old.id))["code"] == "task_not_found"
        await _issued_targets(old.id, None)
        assert calendar == {}

    await denied()
    async with _park_history(old, mirror, seal=True, archive=False):
        await denied()
    await denied()


async def test_frozen_attachment_preserves_both_issued_names(history, workspace):
    old, mirror, jobs = history
    async with async_session_maker() as db, db.begin():
        await db.execute(delete(Job).where(Job.id.in_([job.id for job in jobs])))
        await db.execute(delete(LegacyTaskId).where(LegacyTaskId.task_id == mirror.id))
        parent = await seed_legacy_mirror(
            db, await db.get(AgentTask, old.id), owner_user_id=workspace.user.id, attach_to_task_id=old.id
        )
    target = (parent.id, parent.title_encrypted)
    assert parent.id == old.id and target[1] != old.name
    detail = await api.get_task(old.id)
    assert detail.name == old.name

    async def verify():
        assert await api.get_task(old.id) == detail
        assert await api.list_tasks(1, 0) == [detail]
        assert (await tasks.task_get(old.id))["name"] == old.name
        assert (await tasks.task_result(old.id))["task"]["name"] == old.name
        assert [row["name"] for row in await tasks.task_list()] == [old.name]
        await _issued_targets(old.id, target)

    async def hidden():
        assert await api.list_tasks(1, 0) == []
        assert (await tasks.task_get(old.id))["code"] == "task_not_found"
        with pytest.raises(api.HTTPException) as denied:
            await api.get_task(old.id)
        assert denied.value.status_code == 404

    await verify()
    async with _park_history(old, parent, seal=True):
        await verify()
        with workspace.scope(1):
            await hidden()
        with workspace.scope(grants=frozenset({("agenttask", ActionType.VIEW)})):
            await hidden()
        with workspace.scope(grants=frozenset()):
            for read in (tasks.task_get, tasks.task_result):
                denied = await read(old.id)
                assert denied["code"] == "task_read_forbidden"
                assert old.name not in str(denied) and target[1] not in str(denied)
        async with async_session_maker() as db:
            alias = await db.scalar(select(LegacyTaskId).filter_by(task_id=parent.id))
            original = alias.details
            assert old.name not in str(original) and target[1] not in str(original)
        for patch in (
            {"cron_expr": "0 8 * * *"},
            {"attached": False},
            {"retained_name": encrypt_pii("schedule-attachment:v1:other:forged")},
        ):
            async with async_session_maker() as db, db.begin():
                await db.execute(update(LegacyTaskId).filter_by(id=alias.id).values(details={**original, **patch}))
            await hidden()
        async with async_session_maker() as db, db.begin():
            await db.execute(update(LegacyTaskId).filter_by(id=alias.id).values(details=original))
        for changes in (
            {"version": parent.version + 1},
            {"visibility": "shared"},
            {"owner_user_id": workspace.other_user.id},
        ):
            async with async_session_maker() as db, db.begin():
                await db.execute(update(Task).filter_by(id=parent.id).values(**changes))
            await hidden()
            async with async_session_maker() as db, db.begin():
                await db.execute(
                    update(Task)
                    .filter_by(id=parent.id)
                    .values(version=parent.version, visibility=parent.visibility, owner_user_id=parent.owner_user_id)
                )
        await verify()
    await verify()


@pytest.mark.parametrize("cohort", ["saved", "attached", "unmapped"])
async def test_unarchived_history_requires_original_storage(history, workspace, vk_sources, cohort):
    old, mirror, jobs = history
    source, _ = vk_sources
    async with async_session_maker() as db, db.begin():
        await db.execute(delete(Job).where(Job.id.in_([job.id for job in jobs])))
        row = await db.get(AgentTask, old.id)
        if cohort == "saved":
            row.payload = _selected_plan(source)
            await db.execute(agent_task_sources.insert().values(agent_task_id=old.id, source_id=source))
            await db.flush()
            await compatibility_writer.refresh_agent(db, row)
        else:
            await db.execute(delete(LegacyTaskId).where(LegacyTaskId.task_id == mirror.id))
            if cohort == "attached":
                parent = await seed_legacy_mirror(db, row, owner_user_id=workspace.user.id, attach_to_task_id=old.id)
                assert parent.id == old.id and parent.title_encrypted != old.name

    async def read():
        definition = await tasks.task_get(old.id)
        assert definition["name"] == old.name and "PRIVATE" not in str(definition)
        assert (await tasks.task_result(old.id))["task"] == definition
        page = await tasks.task_list()
        assert [r["name"] for r in page] == [old.name]
        detail = await api.get_task(old.id)
        assert detail.name == old.name and await api.list_tasks(1, 0) == [detail]
        if cohort == "saved":
            assert detail.payload == _selected_plan(source)
            assert definition["plan_status"] == "available" and definition["plan"]["source_ids"] == [source]
        return definition, page, detail

    before = await read()
    if cohort == "saved":
        (baseline,) = await inventory(old.tenant_id)
        assert baseline["comparison"] == {"definition": "match", "access": "match", "plan_links": "match"}
        # Equal payload keys cannot identify the issued plan.
        changed = _selected_plan(source)
        changed["task_plan"]["collection"]["limit"] = 11
        async with async_session_maker() as db, db.begin():
            alias = await db.scalar(select(LegacyTaskId).filter_by(task_id=mirror.id))
            row = await db.get(AgentTask, old.id)
            row.payload = changed
            assert sorted(row.payload) == sorted(alias.details["payload_keys"])
            assert _agent_fingerprint(row) != alias.source_fingerprint
        assert (await api.get_task(old.id)).payload == changed
        (edited,) = await inventory(old.tenant_id)
        assert edited == {**baseline, "comparison": {**baseline["comparison"], "definition": "changed"}}
        async with async_session_maker() as db, db.begin():
            row = await db.get(AgentTask, old.id)
            row.payload = _selected_plan(source)
            await db.flush()
            await compatibility_writer.refresh_agent(db, row)
        before = await read()
        async with async_session_maker() as db, db.begin():
            await db.execute(update(Source).filter_by(id=source).values(is_active=False))
        denied = await tasks.task_get(old.id)
        assert denied["plan_status"] == "source_unavailable" and denied["plan"] is None
        (disabled,) = await inventory(old.tenant_id)
        assert disabled == {**baseline, "comparison": {**baseline["comparison"], "access": "unavailable"}}
        async with async_session_maker() as db, db.begin():
            await db.execute(update(Source).filter_by(id=source).values(is_active=True))
    with workspace.scope(1):
        assert (await tasks.task_get(old.id))["code"] == "task_not_found"
    target = {"saved": (mirror.id, old.name), "attached": (old.id, "Unrelated private task"), "unmapped": None}[cohort]
    await _issued_targets(old.id, target, original_only=cohort == "unmapped")
    report = await inventory(old.tenant_id)
    async with _park_history(old, mirror, seal=True, archive=False):
        await _issued_targets(old.id, target)
        with workspace.scope(1):
            await _issued_targets(old.id, None)
        assert (await tasks.task_get(old.id))["code"] == "task_not_found"
        assert (await tasks.task_result(old.id))["code"] == "task_not_found"
        assert await tasks.task_list() == [] and await api.list_tasks(1, 0) == []
        with pytest.raises(api.HTTPException) as missing:
            await api.get_task(old.id)
        assert missing.value.status_code == 404
    assert await read() == before
    await _issued_targets(old.id, target, original_only=cohort == "unmapped")
    assert await inventory(old.tenant_id) == report
    (entry,) = report
    if cohort == "saved":
        assert entry == baseline
    else:
        assert entry["comparison"] is None
    assert entry["id"] == old.id and entry["source_links"] == int(cohort == "saved")
    assert entry["has_plan_key"] is (cohort == "saved")
    assert entry["has_payload"] is (cohort == "saved")
    assert entry["attached"] is {"saved": False, "attached": True, "unmapped": None}[cohort]
    assert old.name not in str(entry) and "PRIVATE" not in str(entry) and "public update" not in str(entry)


@pytest.mark.parametrize("field", ["agent_scenario_id", "next_run_at", "retained_name"])
async def test_incomplete_archive_cannot_establish_absence(history, field):
    old, mirror, _ = history
    async with _park_history(old, mirror):
        async with async_session_maker() as db, db.begin():
            alias = await db.scalar(select(LegacyTaskId).filter_by(task_id=mirror.id))
            if field != "retained_name":
                assert alias.details[field] is None
            alias.details = {key: value for key, value in alias.details.items() if key != field}
        assert (await tasks.task_get(old.id)).get("code") == "task_not_found"
        assert (await tasks.task_result(old.id)).get("code") == "task_not_found"


async def test_inventory_compares_actual_links_even_when_counts_and_receipts_agree(history, workspace, vk_sources):
    from app.types import SourceType

    old, mirror, _ = history
    local, foreign = vk_sources
    change_link = agent_task_sources.update().where(agent_task_sources.c.agent_task_id == old.id)
    async with async_session_maker() as db, db.begin():
        shared = await db.get(Source, local)
        lane = Source(
            tenant_id=old.tenant_id,
            platform_id=shared.platform_id,
            name="Private lane",
            external_id="private-lane",
            source_type=SourceType.SEARCH,
            owner_task_id=old.id,
            owner_user_id=workspace.user.id,
            is_active=True,
        )
        db.add(lane)
        row = await db.get(AgentTask, old.id)
        row.payload = _selected_plan(local)
        await db.execute(agent_task_sources.insert().values(agent_task_id=old.id, source_id=local))
        await db.flush()
        await compatibility_writer.refresh_agent(db, row)
    (before,) = await inventory(old.tenant_id)
    assert before["comparison"] == {"definition": "match", "access": "match", "plan_links": "match"}
    with pytest.raises(IntegrityError, match="Invalid workspace task source binding"):
        async with async_session_maker() as db, db.begin():
            await db.execute(change_link.values(source_id=foreign))
    assert await inventory(old.tenant_id) == [before]
    async with async_session_maker() as db, db.begin():
        await db.execute(change_link.values(source_id=lane.id))
    (swapped,) = await inventory(old.tenant_id)
    assert swapped == {**before, "comparison": {"definition": "match", "access": "changed", "plan_links": "changed"}}

    # Even a refreshed alias and matching plan cannot turn a private lane into a shared one.
    async with async_session_maker() as db, db.begin():
        row = await db.get(AgentTask, old.id)
        row.payload = _selected_plan(lane.id)
        await db.flush()
        await compatibility_writer.refresh_agent(db, row)
        alias = await db.scalar(select(LegacyTaskId).filter_by(task_id=mirror.id))
    (refreshed,) = await inventory(old.tenant_id)
    assert refreshed == {**before, "comparison": {**before["comparison"], "access": "unavailable"}}
    for value in (old.name, "PRIVATE", "source_ids", alias.source_fingerprint, alias.access_fingerprint):
        assert value not in str(refreshed)
    async with async_session_maker() as db, db.begin():
        await db.execute(change_link.values(source_id=local))
        row = await db.get(AgentTask, old.id)
        row.payload = _selected_plan(local)
        await db.flush()
        await compatibility_writer.refresh_agent(db, row)
    assert await inventory(old.tenant_id) == [before]


async def test_inventory_never_guesses_owner_or_plan(history, workspace):
    old, mirror, _ = history
    async with async_session_maker() as db, db.begin():
        row = await db.get(AgentTask, old.id)
        row.payload = {"task_plan": None}
        await db.flush()
        await compatibility_writer.refresh_agent(db, row)
    (before,) = await inventory(old.tenant_id)
    assert before["comparison"] == {"definition": "match", "access": "match", "plan_links": "invalid"}
    membership = update(TenantUser).filter_by(tenant_id=old.tenant_id, user_id=workspace.user.id)
    async with async_session_maker() as db, db.begin():
        await db.execute(membership.values(is_active=False))
    (revoked,) = await inventory(old.tenant_id)
    assert revoked["comparison"] == {**before["comparison"], "access": "unavailable"}
    async with async_session_maker() as db, db.begin():
        await db.execute(membership.values(is_active=True))
        await db.execute(update(Task).filter_by(id=mirror.id).values(owner_user_id=workspace.other_user.id))
    (reassigned,) = await inventory(old.tenant_id)
    assert reassigned["comparison"]["access"] == "changed"
    async with async_session_maker() as db, db.begin():
        await db.execute(update(Task).filter_by(id=mirror.id).values(owner_user_id=workspace.user.id))
        alias = await db.scalar(select(LegacyTaskId).filter_by(task_id=mirror.id))
        alias.access_fingerprint = alias.source_fingerprint = None
    (missing,) = await inventory(old.tenant_id)
    assert missing["comparison"] == {"definition": "unknown", "access": "unknown", "plan_links": "invalid"}
    async with async_session_maker() as db, db.begin():
        alias = await db.scalar(select(LegacyTaskId).filter_by(task_id=mirror.id))
        alias.details = {**alias.details, "deleted": True}
    (deleted,) = await inventory(old.tenant_id)
    assert deleted["comparison"] is None


async def test_inventory_distinguishes_untrusted_metadata(history):
    old, mirror, _ = history
    async with async_session_maker() as db, db.begin():
        row = await db.get(AgentTask, old.id)
        row.payload = {"task_plan": None}
        row.last_error = "PRIVATE"
        alias = await db.scalar(select(LegacyTaskId).filter_by(task_id=mirror.id))
        alias.details = {"attached": "false"}
    (entry,) = await inventory(old.tenant_id)
    assert entry["has_plan_key"] and entry["has_payload"] and entry["has_last_error"]
    assert entry["attached"] is None and "PRIVATE" not in str(entry)
    assert entry["comparison"] is None


async def test_schedule_result_rechecks_source_and_analysis_identity(history, workspace, vk_sources):
    from app.models import AIAnalytics
    from app.types import SourceType

    old, _, (first, latest, _) = history
    shared, foreign = vk_sources
    async with async_session_maker() as db, db.begin():
        other = AgentTask(
            id=old.id + 1, tenant_id=old.tenant_id, name="Other owner", job_type="collect", cron_expr="@once"
        )
        db.add(other)
        await db.flush()
        common = await db.get(Source, shared)
        common.is_active = False  # Inactive history is still readable.

        def lane(owner):
            return Source(
                tenant_id=old.tenant_id,
                platform_id=common.platform_id,
                name=f"Lane {owner}",
                external_id=f"lane-{owner}",
                source_type=SourceType.SEARCH,
                owner_task_id=owner,
                owner_user_id=workspace.user.id,
            )

        own, private = lane(old.id), lane(other.id)
        db.add_all([own, private])
        await db.flush()
        row = await db.get(AgentTask, old.id)
        row.payload = _selected_plan(own.id)
        await db.execute(agent_task_sources.insert().values(agent_task_id=old.id, source_id=own.id))
        await db.flush()
        await compatibility_writer.refresh_agent(db, row)

        async def analysis(source, title, producer=None):
            record = AIAnalytics(
                tenant_id=old.tenant_id,
                source_id=source,
                producer_job_id=producer,
                analysis_fingerprint=title,
                summary_data={"analysis_title": title},
            )
            db.add(record)
            await db.flush()
            return record.id

        retained = await analysis(shared, "Historical")
        allowed = await analysis(own.id, "Owned", latest.id)
        swapped = await analysis(own.id, "PRIVATE mismatched pair")
        different = await analysis(shared, "PRIVATE other job", first.id)
        hidden = await analysis(private.id, "PRIVATE other lane", latest.id)
        job = await db.get(Job, latest.id)
        job.result = {
            "items": 5,
            "per_source": [
                {"source_id": shared, "analytics_ids": [retained, swapped, different]},
                {"source_id": own.id, "analytics_ids": [allowed]},
                {"source_id": private.id, "analytics_ids": [hidden]},
            ],
            "progress": {
                "attempt": job.attempts,
                "phase": "analysis",
                "total": 4,
                "completed": 1,
                "current": "PRIVATE lane",
                "items": [
                    {"source_id": shared, "name": "Shared", "state": "done"},
                    {"source_id": private.id, "name": "PRIVATE lane", "state": "running"},
                    {"source_id": foreign, "name": "PRIVATE workspace", "state": "waiting"},
                    {"source_id": own.id, "name": "Owned", "state": "waiting"},
                ],
            },
        }

    result = await tasks.task_result(old.id, job_id=latest.id, limit=2)
    assert result["task"]["plan_status"] == "available" and result["task"]["plan"]["source_ids"] == [own.id]
    assert result["counts"] == {"items": 5}
    assert [r["id"] for r in result["analyses"]] == [allowed, retained]
    assert [r["source_id"] for r in result["progress"]["items"]] == [shared, own.id]
    assert result["progress"]["current"] is None and "PRIVATE" not in str(result)
    with workspace.scope(1):
        assert (await tasks.task_result(old.id, job_id=latest.id))["code"] == "task_not_found"

    async with async_session_maker() as db, db.begin():
        await db.execute(update(Source).filter_by(id=own.id).values(owner_task_id=None, is_active=False))
    released = await tasks.task_result(old.id, job_id=latest.id)
    assert released["task"]["plan_status"] == "source_unavailable" and released["task"]["plan"] is None
    assert [r["id"] for r in released["analyses"]] == [retained]
    assert [r["source_id"] for r in released["progress"]["items"]] == [shared]
    assert "PRIVATE" not in str(released)
    async with async_session_maker() as db:
        assert await db.get(AIAnalytics, allowed) is not None
        assert await db.get(AIAnalytics, hidden) is not None


@pytest.mark.parametrize("field", ["segments", "evidence"])
async def test_schedule_result_rechecks_nested_source_references(history, workspace, vk_sources, field):
    from app.models import AIAnalytics

    old, _, (_, latest, _) = history
    shared, foreign = vk_sources
    async with async_session_maker() as db, db.begin():
        job = await db.get(Job, latest.id)
        if field == "segments":
            job.result = {
                "progress": {
                    "attempt": job.attempts,
                    "total": 2,
                    "completed": 0,
                    "items": [],
                    "records": {
                        "collection": {
                            "source_total": 2,
                            "segments": [{"source_id": i} for i in (shared, foreign, 0)],
                        },
                    },
                },
            }
        else:
            record = AIAnalytics(
                tenant_id=old.tenant_id,
                source_id=shared,
                summary_data={
                    "analysis_title": "Shared evidence",
                    "post_evidence": [
                        {"source_id": foreign, "permalink": "https://vk.com/wall-9_1"},
                        {"tenant_id": workspace.tenants[1].id, "permalink": "https://vk.com/wall-9_2"},
                        {"source_id": shared, "tenant_id": old.tenant_id, "permalink": "https://vk.com/wall-1_1"},
                    ],
                },
            )
            db.add(record)
            await db.flush()
            job.result = {"per_source": [{"source_id": shared, "analytics_ids": [record.id]}]}
    result = await tasks.task_result(old.id, job_id=latest.id)
    if field == "segments":
        metrics = result["progress"]["records"]["collection"]
        assert metrics["source_total"] == 2
        assert [segment["source_id"] for segment in metrics["segments"]] == [shared, 0]
    else:
        (entry,) = result["analyses"]
        assert entry["original_links"] == ["https://vk.com/wall-1_1"]
        assert [item["source_id"] for item in entry["post_evidence"]] == [shared]
        assert "wall-9" not in str(result)


@pytest.mark.parametrize("surface", ["configuration", "result"])
async def test_selected_plan_holds_one_transaction_through_projection(
    chat_plan, workspace, history, vk_sources, surface
):
    from sqlalchemy import event

    from app.core.database import async_engine
    from app.models import AIAnalytics
    from app.services.task_results import task_result

    source = vk_sources[0]
    old, _, (_, latest, _) = history
    if surface == "result":
        async with async_session_maker() as db, db.begin():
            analysis = AIAnalytics(tenant_id=old.tenant_id, source_id=source, summary_data={"analysis_title": "Local"})
            db.add(analysis)
            await db.flush()
            job = await db.get(Job, latest.id)
            job.result = {
                "per_source": [{"source_id": source, "analytics_ids": [analysis.id]}],
                "progress": {
                    "attempt": job.attempts,
                    "total": 1,
                    "completed": 1,
                    "items": [{"source_id": source, "name": "Allowed", "state": "done"}],
                },
                "pipeline": {"stages": {"digest": {"state": "completed", "result": {"generated": True}}}},
                "task_digest_delivery": {"run_id": 2147483647, "generation": "synthetic"},
            }

    observations = []

    def observe(connection, _cursor, sql, *_args):
        observations.append((connection.get_transaction(), sql))

    engine = async_engine.sync_engine
    with workspace.scope(), observed_schedule_imports(managers=True) as imports:
        event.listen(engine, "before_cursor_execute", observe)
        try:
            if surface == "configuration":
                definition = await task_configuration(chat_plan)
            else:
                result = await task_result(chat_plan, job_id=latest.id)
                definition = result["task"]
                assert [row["id"] for row in result["analyses"]] == [analysis.id]
                assert [item["source_id"] for item in result["progress"]["items"]] == [source]
                assert result["pipeline"]["stages"]["digest"]["delivery"] == {"status": "unavailable"}
        finally:
            event.remove(engine, "before_cursor_execute", observe)

    assert definition["plan_status"] == "available" and definition["plan"]["source_ids"] == [source]
    assert "SENTINEL" not in str(definition)
    sql = [statement for _, statement in observations]
    assert any("legacy_task_ids" in q and "FOR SHARE" in q for q in sql)
    assert any("maintenance_legacy_fence" in q for q in sql)
    assert any("JOIN t12_drill.agent_task_sources" in q for q in sql)
    if surface == "result":
        assert any("t12_drill.digest_runs" in q for q in sql)
    transactions = {transaction for transaction, _ in observations}
    assert None not in transactions and len(transactions) == 1
    assert "app.models.managers.agent_task_manager" not in imports
    (selection,) = [q for q in sql if "JOIN t12_drill.agent_task_sources" in q]
    assert "t12_drill.social_sources" in selection and "payload" not in selection and "sources.params" not in selection


async def test_selected_plan_requires_scenario_before_reading_links(chat_plan, workspace):
    grants = frozenset({("agenttask", ActionType.VIEW), ("source", ActionType.VIEW)})
    with workspace.scope(grants=grants), observed_sql() as statements:
        result = await task_configuration(chat_plan)
    assert result["plan"] is None and result["plan_status"] == "scenario_access_required"
    assert not any("JOIN t12_drill.agent_task_sources" in sql for sql in statements)


async def test_selected_plan_sees_pending_links_and_rollback(chat_plan, history, workspace, vk_sources):
    from app.services.task_results import _history_subject, _result_for_schedule, _task_definition, task_result
    from app.types import SourceType

    old, _, (_, latest, _) = history
    local, _ = vk_sources
    with workspace.scope(1):
        assert await task_configuration(chat_plan) is None
        assert await task_result(chat_plan, job_id=latest.id) is None

    async with async_session_maker() as db:
        subject = await _history_subject(db, chat_plan)

        async def check(status):
            definition = await _task_definition(db, subject)
            result = await _result_for_schedule(db, subject, job_id=latest.id)
            assert result["task"] == definition and "SENTINEL" not in str(result)
            assert definition["plan_status"] == status
            if status == "available":
                assert definition["plan"]["source_ids"] == [local]
            else:
                assert definition["plan"] is None

        await check("available")
        point = await db.begin_nested()
        await db.execute(update(Source).where(Source.id == local).values(is_active=False))
        await check("source_unavailable")
        await point.rollback()
        await check("available")

        point = await db.begin_nested()
        await db.execute(delete(agent_task_sources).where(agent_task_sources.c.agent_task_id == chat_plan))
        await check("scope_changed")
        await point.rollback()
        await check("available")

        point = await db.begin_nested()
        other = Source(
            tenant_id=old.tenant_id,
            platform_id=(await db.get(Source, local)).platform_id,
            name="Additional selection",
            external_id="103",
            source_type=SourceType.GROUP,
            is_active=True,
        )
        db.add(other)
        await db.flush()
        assert other.id > local
        await db.execute(agent_task_sources.insert().values(agent_task_id=chat_plan, source_id=other.id))
        await check("scope_changed")
        await point.rollback()
        await check("available")


@pytest.mark.parametrize("surface", ["agent_list", "v1_list", "v1_detail", "configuration", "result"])
async def test_live_schedule_projection_matches_reader(history, surface):
    import re
    from zoneinfo import ZoneInfo

    old, _, (_, latest, _) = history
    next_run = datetime(2026, 10, 22, 6, 30, tzinfo=timezone.utc)
    async with async_session_maker() as db, db.begin():
        row = await db.get(AgentTask, old.id)
        row.name = "digest"
        row.cron_expr = "0 8 * * *"
        row.job_type = "digest"
        row.is_active = True
        row.next_run_at = next_run
        row.last_run_at = datetime(2026, 10, 21, 6, 30, tzinfo=timezone.utc)
        row.last_error = "PRIVATE diagnostic"
        row.payload = {"provider_token": "PRIVATE"}
        row.launch_job_id = latest.id
        await db.flush()
        await db.refresh(row)
        expected = api._task_response(row)

    fields = {"id", "name", "cron_expr", "job_type", "is_active", "last_status"}
    with observed_schedule_imports() as imports, observed_sql() as statements:
        if surface == "agent_list":
            fields.add("next_run_at")
            assert await tasks.task_list() == [
                {
                    "id": old.id,
                    "task_url": f"/web/tasks/legacy/agent/{old.id}",
                    "name": "digest",
                    "cron": "0 8 * * *",
                    "job_type": "digest",
                    "active": True,
                    "next_run_at": next_run.astimezone(ZoneInfo(settings.SCHEDULER_TIMEZONE)).strftime(
                        "%d.%m.%Y %H:%M"
                    ),
                    "last_status": "ok",
                }
            ]
        elif surface.startswith("v1"):
            fields = set(api.TaskResponse.model_fields)
            if surface == "v1_list":
                assert await api.list_tasks(1, 0) == [expected]
            else:
                assert await api.get_task(old.id) == expected
        else:
            fields.add("payload")
            if surface == "result":
                fields.add("launch_job_id")
                result = await tasks.task_result(old.id, job_id=latest.id)
                assert result["job_id"] == latest.id and "PRIVATE" not in str(result)
                definition = result["task"]
            else:
                definition = await task_configuration(old.id)
            assert definition["name"] == "digest" and definition["plan_status"] == "legacy"
            assert "PRIVATE" not in str(definition)

    assert not imports
    (sql,) = [q for q in statements if "FROM t12_drill.agent_tasks" in q]
    projection = sql.split("FROM t12_drill.agent_tasks", 1)[0]
    selected = set(re.findall(r"t12_drill\.agent_tasks\.(\w+)", projection))
    assert selected == fields
    assert not any(
        "t12_drill.tasks.title_encrypted" in q or "t12_drill.tasks.description_encrypted" in q for q in statements
    )


@pytest.mark.parametrize("surface", ["history", "detail", "guidance"])
@pytest.mark.parametrize("workspace_id", [True, 1.0, "1", 0, -1, 2**31])
async def test_invalid_history_workspace_stops_before_authorization_or_storage(history, surface, workspace_id):
    from app.core.tenant_context import tenant_scope
    from app.services.task_results import schedule_history, schedule_write_transferred

    old, _, _ = history
    with tenant_scope(workspace_id), observed_schedule_imports() as imports, observed_sql() as queries:
        if surface == "history":
            assert await schedule_history() == []
        elif surface == "detail":
            assert await schedule_detail(old.id) is None
        else:
            assert await schedule_write_transferred(old.id) is None
        assert queries == [] and imports == []


@pytest.mark.parametrize("field", ["retained_dates", "retained_name"])
async def test_incomplete_receipt_never_reopens_live_schedule_or_takes_a_page_slot(history, field):
    from app.services.task_results import schedule_history, task_result

    old, mirror, (job, _, _) = history
    async with async_session_maker() as db, db.begin():
        alias, original = await _archive_simple(db, await db.get(AgentTask, old.id), mirror)
        alias.details = {**original, field: alias.details[field]}
        db.add(AgentTask(id=old.id + 1, tenant_id=old.tenant_id, name="Next", job_type="collect", cron_expr="@once"))

    with observed_sql() as queries:
        assert await schedule_detail(old.id) is None
        assert await task_configuration(old.id) is None
        assert await task_result(old.id, job_id=job.id) is None
        assert not any("FROM t12_drill.agent_tasks" in query for query in queries)
    assert [row.id for row in await schedule_history(limit=1)] == [old.id + 1]
    assert await schedule_history(limit=1, offset=1) == []
    assert [item["id"] for item in await tasks.task_list()] == [old.id + 1]


async def test_unsealed_schedule_reader_does_not_fall_back_to_a_mapping(history):
    from app.services.task_results import schedule_history, schedule_write_transferred

    old, mirror, _ = history
    async with _park_history(old, mirror):
        with observed_schedule_imports() as imports:
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await schedule_history()
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await schedule_write_transferred(old.id)
            # The independently frozen name remains readable without a lookup in the old store.
            assert (await schedule_detail(old.id)).name == old.name
            assert not imports
    assert (await schedule_detail(old.id)).name == old.name
