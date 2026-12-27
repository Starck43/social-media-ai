"""HTTP and real manager regressions. Only generated test_schema rows, never start a worker."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import async_session_maker
from app.core.permissions import operator_permission_scope
from app.core.tenant_context import tenant_scope
from app.jobs.claim_outcomes import JobClaim, OutcomeAck
from app.main import create_application
from app.models import Job, PlatformRole, User
from app.models.audit.action_audit_event import ActionAuditEvent
from app.models.managers.tenant_manager import TenantUserManager
from app.types import PlatformRoleType, WorkspaceRoleType
from tests.shared.account_cleanup import purge_account
from tests.shared.web_session import session_cookie

SECRET = "never-expose-job-data"
PASSWORD = "Synthetic-password-456"


def token(page, name="csrf_token"):
    match = re.search(rf'name="{name}"[^>]*value="([^"]+)"', page.text)
    assert match, (name, page.status_code)
    return match.group(1)


async def promote(user, role):
    with tenant_scope(bypass=True), operator_permission_scope():
        platform = await PlatformRole.objects.get(codename=role.value)
        await User.objects.update_by_id(user.id, role_id=platform.id)


@asynccontextmanager
async def console(role=PlatformRoleType.SUPERUSER):
    async with AsyncClient(
        transport=ASGITransport(app=create_application()), base_url="http://testserver", follow_redirects=True
    ) as client:
        username = "JobTest" + uuid4().hex[:12]
        register = await client.get("/register")
        response = await client.post(
            "/register",
            data={
                "username": username,
                "email": username + "@example.com",
                "password": PASSWORD,
                "workspace": username,
                "_csrf": token(register, "_csrf"),
            },
        )
        assert response.status_code == 200
        user = await User.objects.get(username=username)
        try:
            tenant = (await TenantUserManager().web_memberships(user.id))[0].tenant_id
            await promote(user, role)
            login = await client.get("/admin/login")
            await client.post(
                "/admin/login", data={"username": username, "password": PASSWORD, "csrf_token": token(login)}
            )
            yield client, user, tenant
        finally:
            await promote(user, PlatformRoleType.USER)
            await purge_account(user.id)


async def seed(user, tenant, status, **options):
    now = datetime.now(timezone.utc)
    fields = dict(
        tenant_id=tenant,
        initiated_by_user_id=user.id,
        job_type="learn",
        status=status,
        run_at=now - timedelta(hours=1),
        payload={"private": SECRET},
        result={"private": SECRET},
    )
    if status == "running":
        fields.update(locked_at=now, started_at=now, attempts=1)
    if status in {"done", "failed"}:
        fields.update(started_at=now - timedelta(seconds=1), finished_at=now, attempts=1)
    with tenant_scope(bypass=True), operator_permission_scope():
        return await Job.objects.create(**(fields | options))


async def reload_job(job):
    with tenant_scope(bypass=True), operator_permission_scope():
        return await Job.objects.get(id=job.id)


async def confirmation(client, job, operation):
    path = f"/admin/job/operate/{operation}"
    page = await client.get(path, params={"pks": job.id}, follow_redirects=False)
    assert page.status_code == 200, (operation, page.status_code, page.text[:120])
    assert SECRET not in page.text
    return path, {key: token(page, key) for key in ("csrf_token", "pks", "receipt")}


@pytest.mark.asyncio
async def test_retired_public_queue_no_alias_or_mutation_and_no_user_console_access():
    async with console(PlatformRoleType.USER) as (client, user, tenant):
        job = await seed(user, tenant, "pending")
        settings = await client.get("/web/settings?tab=workspace")
        assert settings.status_code == 200 and "/web/jobs" not in settings.text
        for prefix in ("/jobs", "/web/jobs"):
            for suffix in ("", "/"):
                assert (await client.get(prefix + suffix, follow_redirects=False)).status_code == 404
            for suffix in ("/clear", f"/{job.id}/run", f"/{job.id}/delete", f"/{job.id}/cancel"):
                refusal = await client.post(
                    prefix + suffix, data={"_csrf": token(settings, "_csrf")}, follow_redirects=False
                )
                assert refusal.status_code == 404
        async with AsyncClient(
            transport=ASGITransport(app=create_application()), base_url="http://testserver"
        ) as anonymous:
            for outsider in (client, anonymous):
                for path in (
                    "/admin/job/list",
                    f"/admin/job/details/{job.id}",
                    f"/admin/job/edit/{job.id}",
                    f"/admin/job/operate/delete?pks={job.id}",
                ):
                    response = await outsider.get(path, follow_redirects=False)
                    assert response.status_code in {302, 303} and "/admin/login" in response.headers["location"]
                denied = await outsider.post(
                    "/admin/job/operate/delete", data={"pks": str(job.id)}, follow_redirects=False
                )
                assert denied.status_code == 403
        assert (await reload_job(job)).status == "pending"


@pytest.mark.asyncio
async def test_queue_health_redaction_filters_and_noneditable_evidence():
    async with console() as (client, user, tenant):
        pending = await seed(user, tenant, "pending")
        clean = await seed(user, tenant, "done")
        uncertain = await seed(
            user, tenant, "failed", error="Queue outcome unconfirmed; inspect before retry. timeout " + SECRET
        )
        partial = await seed(user, tenant, "done", result={"errors": 1, "private": SECRET})
        progress = await seed(
            user,
            tenant,
            "running",
            result={
                "progress": {"attempt": 1, "completed": 2, "total": 3, "items": [{"name": SECRET, "state": "done"}]}
            },
        )
        await seed(
            user,
            tenant,
            "running",
            result={"progress": {"attempt": 1, "phase": [], "completed": 4, "total": 5, "items": []}},
        )
        await seed(
            user, tenant, "running", result={"progress": {"attempt": 2, "completed": 7, "total": 9, "items": []}}
        )
        await seed(
            user,
            tenant,
            "running",
            locked_at=datetime.now(timezone.utc) - timedelta(minutes=5),
            result={"progress": {"attempt": 1, "completed": 5, "total": 8, "items": []}},
        )
        default = await client.get("/admin/job/list")
        everything = await client.get("/admin/job/list?queue=all")
        assert default.status_code == everything.status_code == 200
        assert "Запуск задачи" in default.text and "agent_task_id" not in default.text
        assert f'/details/{clean.id}"' not in default.text and f'/details/{clean.id}"' in everything.text
        assert f'/details/{uncertain.id}"' in default.text and f'/details/{pending.id}"' in default.text
        active = await client.get("/admin/job/list?queue=active")
        history = await client.get("/admin/job/list?queue=history")
        assert active.status_code == history.status_code == 200
        assert "Долго ждут запуска" in active.text and "Итог не подтверждён" in active.text
        assert "2 / 3" in active.text and "Нужна проверка" in active.text
        assert SECRET not in active.text + history.text
        assert "4 / 5" not in active.text and "7 / 9" not in active.text and "5 / 8" not in active.text
        for job in (pending, uncertain, partial, progress):
            assert f'/details/{job.id}"' in active.text and f'/details/{job.id}"' not in history.text
        assert f'/details/{clean.id}"' in history.text and f'/details/{clean.id}"' not in active.text
        for action in ("edit", "details"):
            page = await client.get(f"/admin/job/{action}/{uncertain.id}")
            assert page.status_code == 200 and SECRET not in page.text and "Время ожидания истекло" in page.text
            assert "agent_task_id" not in page.text
            assert "data-job-action=" not in page.text
            editable = await client.get(f"/admin/job/{action}/{clean.id}")
            assert editable.status_code == 200 and 'data-job-action="replay"' in editable.text
            assert 'data-job-action="delete"' in editable.text and SECRET not in editable.text
        _, fields = await confirmation(client, pending, "delete")
        write = await client.post(
            f"/admin/job/edit/{clean.id}",
            data={"csrf_token": fields["csrf_token"], "status": "running"},
            follow_redirects=False,
        )
        assert write.status_code == 405
        assert (await reload_job(clean)).status == "done"


@pytest.mark.asyncio
async def test_approval_scope_tampering_protected_jobs_and_replay_admission():
    async with console() as (client, user, tenant), console(PlatformRoleType.USER) as (_, foreign, other):
        parent = await seed(user, tenant, "failed", error=SECRET)
        remote = await seed(foreign, other, "done")
        # A conflicting actor column must not turn a scheduler receipt into
        # manual work. Only synthetic admission evidence; no poller or cutover.
        scheduler = await seed(user, tenant, "done")
        with tenant_scope(tenant):
            async with async_session_maker() as db, db.begin():
                await ActionAuditEvent.objects.record_success(
                    session=db,
                    actor_kind="scheduler",
                    actor_id="scheduler",
                    action="scheduling.task_admit",
                    resource_kind="agent_task",
                    resource_id=scheduler.id,
                    job_id=scheduler.id,
                )
        for protected in (
            scheduler,
            await seed(user, tenant, "done", initiated_by_user_id=None),
            await seed(user, tenant, "done", job_type="prune"),
            await seed(user, tenant, "failed", error="Cancelled by operator"),
            await seed(user, tenant, "done", result={"review_required": "yes"}),
        ):
            for operation in ("delete", "replay", "cancel"):
                denied = await client.get(f"/admin/job/operate/{operation}?pks={protected.id}", follow_redirects=False)
                assert denied.status_code == 409
            assert await reload_job(protected)
        for operation in ("delete", "replay", "cancel"):
            assert (await client.get(f"/admin/job/operate/{operation}?pks={remote.id}")).status_code == 404
        path, fields = await confirmation(client, parent, "replay")
        for suffix in ("clear", "run", "unknown"):
            assert (await client.get(f"/admin/job/operate/{suffix}?pks={parent.id}")).status_code == 404
        assert (await client.get(f"/admin/job/operate/delete?pks={parent.id}&pks={remote.id}")).status_code == 400
        assert (await reload_job(parent)).error == SECRET
        for invalid, expected in (
            ({"csrf_token": ""}, 403),
            ({"receipt": "bad"}, 403),
            ({"pks": str(remote.id)}, 404),
            ({"pks": f"{parent.id},2"}, 400),
        ):
            assert (await client.post(path, data=fields | invalid, follow_redirects=False)).status_code == expected
        assert (await client.post(path + "?pks=1", data=fields)).status_code == 400
        assert (await client.post(path, data=fields | {"tenant_id": str(other)})).status_code == 400
        assert (await client.post("/admin/job/operate/delete", data=fields)).status_code == 409
        with tenant_scope(bypass=True), operator_permission_scope():
            assert not list(await Job.objects.filter(tenant_id=tenant, status="pending"))
        posted = await client.post(path, data=fields, follow_redirects=False)
        assert posted.status_code == 303
        assert (await client.post(path, data=fields, follow_redirects=False)).status_code == 409
        with tenant_scope(bypass=True), operator_permission_scope():
            children = list(await Job.objects.filter(tenant_id=tenant, status="pending"))
        assert len(children) == 1
        child = children[0]
        assert child.payload["retry_of_job_id"] == parent.id and child.initiated_by_user_id == user.id
        assert child.attempts == 0 and child.agent_task_id is None and child.task_run_id is None
        assert (await reload_job(parent)).error == SECRET and (await reload_job(remote)).status == "done"
        assert (await client.get(f"/admin/job/operate/delete?pks={parent.id}")).status_code == 409


@pytest.mark.asyncio
async def test_cancel_fences_generation_and_delete_only_available_standalone_receipts():
    async with console() as (client, user, tenant):
        pending = await seed(user, tenant, "pending")
        path, fields = await confirmation(client, pending, "delete")
        now = datetime.now(timezone.utc)
        with tenant_scope(bypass=True), operator_permission_scope():
            await Job.objects.update_by_id(pending.id, status="running", attempts=1, started_at=now, locked_at=now)
        assert (await client.post(path, data=fields)).status_code == 409
        assert (await reload_job(pending)).status == "running"
        assert (await client.get(f"/admin/job/operate/delete?pks={pending.id}")).status_code == 409
        path, fields = await confirmation(client, pending, "cancel")
        with tenant_scope(bypass=True), operator_permission_scope():
            await Job.objects.update_by_id(pending.id, attempts=2, started_at=now + timedelta(seconds=1))
        assert (await client.post(path, data=fields)).status_code == 409
        assert (await reload_job(pending)).status == "running"
        assert (await client.get(f"/admin/job/operate/delete?pks={pending.id}")).status_code == 409
        path, fields = await confirmation(client, pending, "cancel")
        snapshot = JobClaim.capture(await reload_job(pending))
        assert (await client.post(path, data=fields, follow_redirects=False)).status_code == 303
        with tenant_scope(tenant):
            late = await Job.objects.mark_done(pending.id, result={"late": True}, claim=snapshot)
            assert late.acknowledgement == OutcomeAck.CLAIM_LOST
        row = await reload_job(pending)
        assert row.status == "failed" and row.error == "Cancelled by operator" and row.result == pending.result
        assert (await client.get(f"/admin/job/operate/delete?pks={row.id}")).status_code == 409
        for status in ("pending", "done", "failed"):
            safe = await seed(user, tenant, status)
            path, fields = await confirmation(client, safe, "delete")
            assert await reload_job(safe)
            assert (await client.post(path, data=fields, follow_redirects=False)).status_code == 303
            assert await reload_job(safe) is None
            assert (await client.post(path, data=fields, follow_redirects=False)).status_code == 404
            assert await reload_job(row)


@pytest.mark.asyncio
async def test_workspace_admin_is_not_global_and_viewer_membership_cannot_operate():
    async with (
        console(PlatformRoleType.ADMIN) as (client, operator, own),
        console(PlatformRoleType.USER) as (_, other, foreign),
    ):
        local = await seed(operator, own, "pending")
        remote = await seed(other, foreign, "pending")
        page = await client.get("/admin/job/list")
        assert page.status_code == 200
        assert f'/details/{local.id}"' in page.text and f'/details/{remote.id}"' not in page.text
        for action in ("details", "edit"):
            assert (await client.get(f"/admin/job/{action}/{remote.id}", follow_redirects=False)).status_code == 404
        path, fields = await confirmation(client, local, "delete")
        assert (
            await client.post(path, data=fields | {"pks": str(remote.id)}, follow_redirects=False)
        ).status_code == 404
        await TenantUserManager().add_web_member(
            tenant_id=foreign, user_id=operator.id, role=WorkspaceRoleType.VIEWER.value
        )
        client.cookies.clear()
        client.cookies.set("session", session_cookie(operator, foreign), domain="testserver.local")
        for path in (
            "/admin/job/list",
            f"/admin/job/details/{remote.id}",
            f"/admin/job/edit/{remote.id}",
            f"/admin/job/operate/delete?pks={remote.id}",
        ):
            response = await client.get(path, follow_redirects=False)
            assert response.status_code == 403, (path, response.status_code)
        assert await reload_job(local) and await reload_job(remote)


@pytest.mark.asyncio
@pytest.mark.tenancy
async def test_maintenance_skips_are_visible_only_in_selected_workspace():
    from app.models.scheduling.maintenance import MaintenanceSchedule
    from app.tasks.maintenance import definition_hash, tick_maintenance

    now = datetime(2026, 1, 5, 6, 5, tzinfo=timezone.utc)
    async with (
        console(PlatformRoleType.ADMIN) as (client, _, own),
        console(PlatformRoleType.USER) as (_, _, foreign),
    ):
        for tenant, name in ((own, "document-approvals-expire"), (foreign, "planner-reminders-dispatch")):
            with tenant_scope(tenant), operator_permission_scope():
                async with async_session_maker() as db, db.begin():
                    db.add(
                        MaintenanceSchedule(
                            tenant_id=tenant,
                            name=name,
                            definition_hash=definition_hash(name),
                            enabled=True,
                            next_run_at=now,
                        )
                    )
                assert await tick_maintenance(tenant, now, "UTC") == {"due": 1, "enqueued": 0, "failed": 0}
        page = await client.get("/admin/job/list")
        assert page.status_code == 200
        assert "Системные расписания" in page.text
        assert "Сроки согласования" in page.text and "Напоминания планировщика" not in page.text
        assert "Нет работы к запуску" in page.text
        assert "05.01.2026 06:05" in page.text and "05.01.2026 06:06" in page.text
