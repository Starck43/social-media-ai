"""Two synthetic workspaces must agree on one complete, reversible removal."""

import asyncio
import json
import re
from datetime import timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import CollectedItem, Job, MaintenanceSchedule, Tenant
from app.models.audit.action_audit_event import ActionAuditEvent
from app.tasks.bootstrap import DEFAULT_TASKS, RETIRED_SOURCE_DEFAULTS
from app.tasks.cron import next_run_at, resolve_tz
from app.tasks.maintenance import check_guards
from scripts.inspect_legacy_tasks import admission_audit, schedule_review, storage_review
from tests.jobs.test_p22_t12_system_schedules import NOW, _move, _seed, _transferred
from tests.shared.maintenance_storage import observed_sql, run_removal_command

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _populate(workspace):
    """Transfer eight defaults per tenant. Keep one old and one native receipt."""
    for index, tenant in enumerate(workspace.tenants):
        with workspace.scope(index):
            zone = resolve_tz(tenant)
            for name, (cron, kind, payload) in (DEFAULT_TASKS | RETIRED_SOURCE_DEFAULTS).items():
                live = name in DEFAULT_TASKS
                task = await _seed(tenant.id, name, is_active=live, next_run_at=next_run_at(cron, zone, after=NOW))
                if not live:
                    continue
                await _move(tenant.id, task)
                if name != ("planner-events-daily", "hourly-learn")[index]:
                    continue
                async with async_session_maker() as db, db.begin():
                    cursor = await _transferred(db, task)
                    job = Job(
                        tenant_id=tenant.id,
                        job_type=kind,
                        payload=payload,
                        run_at=NOW,
                        status="done",
                        result={"synthetic": True},
                        llm_cost=0.0,
                    )
                    db.add(job)
                    await db.flush()
                    await ActionAuditEvent.objects.record_success(
                        session=db,
                        actor_kind="scheduler",
                        actor_id="scheduler",
                        action="scheduling.maintenance_admit" if index else "scheduling.task_admit",
                        resource_kind="maintenance_schedule" if index else "agent_task",
                        resource_id=cursor.id if index else task,
                        job_id=job.id,
                    )
                    cursor.legacy_receipt = not index
                    cursor.last_run_at = NOW
                    cursor.last_job_id = job.id
                    if index:
                        cursor.last_checked_at = NOW
    return tuple(t.id for t in workspace.tenants)


async def _evidence(workspace):
    reports = []
    for index, tenant in enumerate(workspace.tenants):
        with workspace.scope(index):
            reports.append((await schedule_review(tenant.id), await admission_audit(tenant.id)))
    async with async_session_maker() as db:
        assert await check_guards(db)
        jobs = (await db.execute(select(Job.id, Job.tenant_id, Job.result, Job.llm_cost).order_by(Job.id))).all()
    assert [row.tenant_id for row in jobs] == [tenant.id for tenant in workspace.tenants]
    assert all(j.result == {"synthetic": True} and j.llm_cost == 0 for j in jobs)
    return reports, jobs, await storage_review()


async def test_cohort_command_pins_every_workspace_and_reports_no_identifiers(drill, workspace, monkeypatch):
    tenants = await _populate(workspace)
    before = await _evidence(workspace)
    args = ("--cohort", *map(str, tenants))
    monkeypatch.setenv("DEBUG", "true")
    inspection = run_removal_command(*args, "--inspect")
    assert inspection.returncode == 0 and not inspection.stderr
    report = json.loads(inspection.stdout)
    mark = report.pop("watermark")
    assert re.fullmatch("[a-f0-9]{64}", mark)
    assert report == {"outcome": "inspected", "transferred": 16, "disposable": 4}
    for flags in (
        args,
        (*args, "--inspect", "--watermark", mark),
        (*args, "--tenant-id", str(tenants[0]), "--inspect"),
    ):
        bad = run_removal_command(*flags)
        assert bad.returncode == 2 and not bad.stdout and mark not in bad.stderr
    result = run_removal_command(*args, "--watermark", mark)
    assert result.returncode == 0 and not result.stderr
    assert json.loads(result.stdout) == {**report, "outcome": "rolled_back"}
    refused = run_removal_command(*args, "--watermark", "0" * 64)
    assert refused.returncode == 1 and not refused.stdout
    assert refused.stderr == "Schedule removal rehearsal refused. Check the private target and dependencies.\n"
    assert await _evidence(workspace) == before


async def test_cohort_drops_both_stores_under_locks_then_restores_every_receipt(drill, workspace, monkeypatch):
    from app.core.config import settings
    from app.services.billing.payer import resolve_scheduled_workspace_owner
    from scripts.rehearse_schedule_removal import rehearse_cohort, rehearse_removal

    tenants = await _populate(workspace)
    before = await _evidence(workspace)
    for index, tenant in enumerate(tenants):
        with workspace.scope(index):
            assert (await resolve_scheduled_workspace_owner(tenant_id=tenant)).payer_user_id == workspace.user.id
    with observed_sql() as sql:
        mark = await rehearse_cohort(tenants)
        with monkeypatch.context() as personal:
            personal.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
            with pytest.raises(RuntimeError, match="unverified workspace payer"):
                await rehearse_cohort(tenants, watermark=mark)
        with pytest.raises(RuntimeError, match="Expected empty"):
            await rehearse_removal()
    assert not any(q.startswith(("ALTER TABLE", "DROP TABLE")) for q in sql)
    with observed_sql() as sql:
        assert await asyncio.wait_for(rehearse_cohort(tenants, watermark=mark), timeout=20) == mark
    drops = [q for q in sql if q.startswith("DROP TABLE")]
    assert drops == ["DROP TABLE t12_drill.agent_task_sources RESTRICT", "DROP TABLE t12_drill.agent_tasks RESTRICT"]
    ddl = next(i for i, q in enumerate(sql) if q.startswith("ALTER TABLE"))
    locks = " ".join(q for q in sql[:ddl] if q.strip().startswith("LOCK TABLE")).replace('"', "")
    for name in (
        "maintenance_schedules",
        "jobs",
        "action_audit_events",
        "maintenance_consents",
        "tenant_users",
        "collected_items",
        "users",
        "workspace_roles",
        "social_sources",
        "morning_brief_writers",
    ):
        assert f"t12_drill.{name}" in locks
    assert "ACCESS EXCLUSIVE" in locks
    tail = sql[sql.index(drops[1]) + 1 :]
    rollback = next(i for i, q in enumerate(tail) if q.startswith("ROLLBACK TO SAVEPOINT"))
    assert any("FROM t12_drill.maintenance_schedules" in q for q in tail[:rollback])
    assert any("FROM t12_drill.maintenance_schedules" in q for q in tail[rollback + 1 :])
    assert await _evidence(workspace) == before


async def test_cohort_cannot_expand_a_tenant_or_bypass_scope(drill, workspace):
    from scripts.rehearse_schedule_removal import rehearse_cohort

    a, b = (t.id for t in workspace.tenants)
    with observed_sql() as sql:
        for pair in ((a, a), (a,), (True, b), (a, 0), (a, b, 3)):
            with pytest.raises(ValueError):
                await rehearse_cohort(pair)
        for scope in (workspace.scope(0), workspace.scope(1), tenant_scope(bypass=True)):
            with scope, pytest.raises(ValueError):
                await rehearse_cohort((a, b))
        with pytest.raises(ValueError):
            await rehearse_cohort((a, b), watermark="")
        assert not sql


@pytest.mark.parametrize(
    "drift",
    [
        "due",
        "idle",
        "payer",
        "owner",
        "definition",
        "busy",
        "missing_job",
        "wrong_pair",
        "staged",
        "consent",
        "unreviewed",
        "cost",
        "race",
    ],
)
async def test_cohort_rejects_drift_in_second_workspace_before_ddl(drill, workspace, drift):
    from scripts.rehearse_schedule_removal import rehearse_cohort

    tenants = await _populate(workspace)
    mark = await rehearse_cohort(tenants)
    other = tenants[1]
    async with async_session_maker() as db, db.begin():
        tenant = await db.get(Tenant, other)
        job = await db.scalar(select(Job).where(Job.tenant_id == other))
        name = "weekly-reflect" if drift == "idle" else "hourly-learn"
        cursor = await db.scalar(select(MaintenanceSchedule).filter_by(tenant_id=other, name=name))
        if drift in {"due", "idle"}:
            cursor.next_run_at += timedelta(minutes=1)
        elif drift == "payer":
            tenant.plan_holder_user_id = workspace.other_user.id
        elif drift == "owner":
            await db.execute(text("UPDATE t12_drill.tenant_users SET is_active=false WHERE tenant_id=:t"), {"t": other})
        elif drift == "definition":
            cursor.definition_hash = "f" * 64
        elif drift == "busy":
            job.status = "running"
        elif drift == "missing_job":
            cursor.last_job_id = 2147483001
        elif drift == "wrong_pair":
            tenant.slug = "plan-" + "0" * 32 + "-1"
        elif drift == "staged":
            db.add(CollectedItem(tenant_id=other, source_id=2, content_hash="b" * 64))
        elif drift == "consent":
            cursor.last_consent_id = 100
        elif drift == "unreviewed":
            db.add(Job(tenant_id=other, job_type=job.job_type, payload=job.payload, run_at=NOW, status="pending"))
        elif drift == "cost":
            job.llm_cost = 0.5
    with observed_sql() as sql:
        async with async_session_maker() as blocker, blocker.begin():
            if drift == "race":
                await blocker.execute(text("LOCK TABLE t12_drill.jobs IN ROW EXCLUSIVE MODE"))
                with pytest.raises(DBAPIError) as error:
                    await rehearse_cohort(tenants, watermark=mark)
                assert error.value.orig.sqlstate == "55P03"
            else:
                with pytest.raises((RuntimeError, ValueError)):
                    await rehearse_cohort(tenants, watermark=mark)
                if drift == "cost":
                    assert await rehearse_cohort(tenants) != mark
                else:
                    with pytest.raises((RuntimeError, ValueError)):
                        await rehearse_cohort(tenants)
            assert not any(q.startswith(("ALTER TABLE", "DROP TABLE")) for q in sql)
            assert await check_guards(blocker)


@pytest.mark.parametrize("drift", ["demote", "password", "membership"])
async def test_cohort_pin_protects_platform_owner_outside_payer_role(drill, workspace, drift):
    from app.models import PlatformRole, TenantUser, User
    from scripts.rehearse_schedule_removal import rehearse_cohort

    tenants = await _populate(workspace)
    actor = workspace.other_user.id
    async with async_session_maker() as db, db.begin():
        owner = await db.get(User, actor)
        previous = owner.role_id
        owner.role_id = await db.scalar(select(PlatformRole.id).filter_by(codename="superuser"))
    mark = await rehearse_cohort(tenants)
    assert await rehearse_cohort(tenants, watermark=mark) == mark
    async with async_session_maker() as db, db.begin():
        owner = await db.get(User, actor)
        if drift == "demote":
            owner.role_id = previous
        elif drift == "password":
            owner.hashed_password = "changed-synthetic"
        else:
            membership = await db.scalar(select(TenantUser).filter_by(tenant_id=tenants[0], user_id=actor))
            membership.is_active = False
    with observed_sql() as sql, pytest.raises(ValueError, match="cohort changed"):
        await rehearse_cohort(tenants, watermark=mark)
    assert not any(q.startswith(("ALTER TABLE", "DROP TABLE")) for q in sql)


async def test_owner_vault_can_renew_but_cannot_change_hands_during_handoff(drill, workspace, monkeypatch):
    from cryptography.fernet import Fernet

    from app.core.config import settings
    from app.models import PlatformRole, User, UserCredential
    from app.utils.crypto import decrypt_secret, encrypt_secret
    from scripts.rehearse_schedule_removal import rehearse_cohort

    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    tenants = await _populate(workspace)
    actor = workspace.user.id
    async with async_session_maker() as db, db.begin():
        owner = await db.get(User, actor)
        owner.role_id = await db.scalar(select(PlatformRole.id).filter_by(codename="superuser"))
        token = UserCredential(
            user_id=actor,
            platform="vk",
            kind="user_token",
            secret_encrypted=encrypt_secret("synthetic"),
            refresh_secret_encrypted=encrypt_secret("initial"),
            meta={"refresh_available": True},
        )
        db.add(token)
    mark = await rehearse_cohort(tenants)
    async with async_session_maker() as db, db.begin():
        row = await db.get(UserCredential, token.id)
        row.secret_encrypted = encrypt_secret("renewed")
        row.refresh_secret_encrypted = encrypt_secret("rotated")
    assert await rehearse_cohort(tenants, watermark=mark) == mark
    async with async_session_maker() as db, db.begin():
        row = await db.get(UserCredential, token.id)
        assert row.user_id == actor and row.is_active and row.reveal() == "renewed"
        assert decrypt_secret(row.refresh_secret_encrypted) == "rotated"
        row.user_id = workspace.other_user.id
    with observed_sql() as sql, pytest.raises(ValueError, match="cohort changed"):
        await rehearse_cohort(tenants, watermark=mark)
    assert not any(q.startswith(("ALTER TABLE", "DROP TABLE")) for q in sql)
