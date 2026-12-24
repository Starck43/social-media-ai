"""Digest run attribution, with a private socket-only retirement probe."""

from datetime import date

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import service_permission_scope
from app.core.tenant_context import TenantContextError, tenant_scope
from app.models import DigestRun
from app.models.managers.base_manager import BaseManager
from app.models.managers.digest_run_manager import DigestRunInProgress
from tests.shared.fixtures.digest_workspace import digest_workspace
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import without_schedules

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
WINDOW = dict(period="day", period_start=date(2026, 10, 8), period_end=date(2026, 10, 8), channel="auto")


async def _schedule(kind="digest"):
    with service_permission_scope("agenttask", "create"):
        return await create_legacy_schedule(name=f"Historical {kind}", cron_expr="0 9 * * *", job_type=kind)


@pytest.mark.parametrize("generic", [False, True], ids=["registered", "base"])
@pytest.mark.parametrize("operation", ["insert", "mixed", "attach", "detach", "bulk_attach", "bulk_detach"])
async def test_direct_attribution_is_read_only(generic, operation):
    manager = BaseManager(DigestRun) if generic else DigestRun.objects
    async with digest_workspace() as tenant:
        with tenant_scope(tenant.id):
            task = await _schedule()
            claim = await DigestRun.objects.start_run(agent_task_id=task.id, **WINDOW)
            async with async_session_maker() as db, db.begin():
                manual = await manager.create(session=db, **dict(WINDOW, period_start=date(2026, 10, 7)))
                assert await manager.bulk_create([dict(WINDOW, agent_task_id=None)], session=db) == 1
                with pytest.raises(PermissionError, match="DigestRun.agent_task_id"):
                    if operation == "insert":
                        await manager.create(
                            session=db, agent_task_id=task.id, **dict(WINDOW, period_end=date(2026, 10, 9))
                        )
                    elif operation == "mixed":
                        linked = dict(WINDOW, agent_task_id=task.id, period_end=date(2026, 10, 9))
                        await manager.bulk_create([WINDOW, linked], session=db)
                    elif operation == "attach":
                        await manager.update_by_id(manual.id, session=db, agent_task_id=task.id)
                    elif operation == "detach":
                        await manager.update_by_id(claim.id, session=db, agent_task_id=None)
                    elif operation == "bulk_attach":
                        await manager.filter(session=db, id=manual.id).update(agent_task_id=task.id)
                    else:
                        await manager.filter(session=db, id=claim.id).update(agent_task_id=None)
                assert db.in_transaction()
                rows = await db.execute(
                    select(DigestRun.id, DigestRun.agent_task_id).where(DigestRun.tenant_id == tenant.id)
                )
                saved = dict(rows.all())
                assert len(saved) == 3 and saved[claim.id] == task.id and list(saved.values()).count(None) == 2
                assert (await manager.update_by_id(manual.id, session=db, status="skipped")).status == "skipped"


@pytest.mark.parametrize("kind", ["foreign", "wrong_type", "missing", "invalid", "bypass"])
async def test_claim_requires_a_digest_in_the_current_workspace(kind):
    async with digest_workspace() as tenant, digest_workspace() as other:
        with tenant_scope(other.id if kind == "foreign" else tenant.id):
            task = await _schedule("collect" if kind == "wrong_type" else "digest")
        task_id = {"invalid": True, "missing": 2**31 - 1}.get(kind, task.id)
        with tenant_scope(tenant.id), pytest.raises(TenantContextError, match="Digest schedule unavailable"):
            if kind == "bypass":
                with tenant_scope(tenant.id, bypass=True):
                    await DigestRun.objects.start_run(agent_task_id=task_id, **WINDOW)
            else:
                await DigestRun.objects.start_run(agent_task_id=task_id, **WINDOW)
        with tenant_scope(tenant.id):
            assert await DigestRun.objects.count() == 0


async def test_failed_checkpoint_cannot_be_taken_by_a_legacy_claim():
    async with digest_workspace() as tenant:
        with tenant_scope(tenant.id):
            task = await _schedule()
            claim = await DigestRun.objects.start_run(agent_task_id=task.id, **WINDOW)
            evidence = {"unknown": "preserve"}
            before = await DigestRun.objects.update_by_id(claim.id, status="failed", delivery_state=evidence)
            with pytest.raises(DigestRunInProgress):
                await DigestRun.objects.start_run(agent_task_id=task.id, force=True, **WINDOW)
            row = await DigestRun.objects.get(id=claim.id)
            assert (row.status, row.updated_at, row.delivery_state) == ("failed", before.updated_at, evidence)


async def test_retired_claim_fails_before_insert_and_preserves_manual_history():
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires private socket-only T85 cluster")
    async with digest_workspace() as tenant:
        with tenant_scope(tenant.id):
            async with without_schedules(seal=True):
                with pytest.raises(TenantContextError, match="Digest schedule unavailable"):
                    await DigestRun.objects.start_run(agent_task_id=71, **WINDOW)
                assert await DigestRun.objects.count() == 0
                manual = await DigestRun.objects.start_run(agent_task_id=None, **WINDOW)
                assert manual.tenant_id == tenant.id and manual.agent_task_id is None
            assert (await DigestRun.objects.get(id=manual.id)).status == "pending"


async def test_inactive_workspace_cannot_retake_an_existing_run():
    from app.models import Tenant

    async with digest_workspace() as tenant:
        with tenant_scope(tenant.id):
            task = await _schedule()
            run = await DigestRun.objects.start_run(agent_task_id=task.id, **WINDOW)
            await DigestRun.objects.update_by_id(run.id, status="failed")
            await Tenant.objects.update_by_id(tenant.id, is_active=False)
            with pytest.raises(TenantContextError, match="Digest schedule unavailable"):
                await DigestRun.objects.start_run(agent_task_id=task.id, force=True, **WINDOW)
            assert (await DigestRun.objects.get(id=run.id)).status == "failed"


async def test_claim_keeps_both_origin_locks_through_insert_and_reuse(monkeypatch):
    from sqlalchemy.exc import DBAPIError

    from app.models.managers.base_manager import QuerySet

    manager = DigestRun.objects
    create, update = manager._create_row, QuerySet.update
    observed = []

    async with digest_workspace() as tenant:
        with tenant_scope(tenant.id):
            task = await _schedule()

            async def check_locks(operation):
                for row in (tenant, task):
                    identity = type(row).id
                    async with async_session_maker() as competing:
                        with pytest.raises(DBAPIError) as conflict:
                            await competing.scalar(
                                select(identity).where(identity == row.id).with_for_update(nowait=True)
                            )
                        assert conflict.value.orig.sqlstate == "55P03"
                observed.append(operation)

            async def insert(session, **kwargs):
                await check_locks("insert")
                return await create(session, **kwargs)

            async def reuse(query, **kwargs):
                await check_locks("reuse")
                return await update(query, **kwargs)

            monkeypatch.setattr(manager, "_create_row", insert)
            monkeypatch.setattr(QuerySet, "update", reuse)
            first = await manager.start_run(agent_task_id=task.id, **WINDOW)
            await manager.update_by_id(first.id, status="failed")
            second = await manager.start_run(agent_task_id=task.id, **WINDOW)
            assert observed == ["insert", "reuse"]
            assert second.id == first.id and second.status == "pending"
