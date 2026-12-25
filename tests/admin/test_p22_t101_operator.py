"""Real operator confirmations and queue evidence across private schedule retirement."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.orm import joinedload

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.jobs.claim_outcomes import JobClaim, OutcomeAck
from app.jobs.operator_policy import available_operations, operator_stamp, verified_launch_contraction
from app.models import Job, MaintenanceSchedule, User
from app.models.audit.action_audit_event import ActionAuditEvent
from app.models.planner import LegacyTaskId
from app.models.tenancy.entitlement_usage import EntitlementUsage
from app.tasks.maintenance import definition_hash
from scripts.rehearse_task_fence import _check_target
from tests.admin.test_p22_t82_job_controls import SECRET, confirmation, console, reload_job, seed
from tests.shared.legacy_schedules import AgentTask
from tests.shared.legacy_source_links import seed_source_links
from tests.shared.maintenance_storage import without_schedules

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
async def private_target():
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires private T85 storage rehearsal")
    async with async_session_maker() as db:
        await _check_target(db)


async def _operator(user):
    async with async_session_maker() as db:
        return await db.scalar(select(User).options(joinedload(User.role)).where(User.id == user.id))


def _receipt(tenant, job, namespace="agent"):
    # Even unresolved history is evidence, never authority to launch or delete.
    return LegacyTaskId(
        tenant_id=tenant,
        legacy_namespace=namespace,
        legacy_id=job.id,
        resolution="unresolved",
        details={"source_table": "agent_tasks", "retained_result": {"last_status": "ok", "launch_job_id": job.id}},
    )


async def test_signed_actions_cross_the_switch_without_dispatch_or_stale_claims():
    async with console() as (client, user, tenant):
        parent = await seed(user, tenant, "done")
        disposable = await seed(user, tenant, "pending")
        active = await seed(user, tenant, "running")
        path, fields = await confirmation(client, active, "cancel")
        async with without_schedules(seal=True, launches=True):
            page = await client.get(f"/admin/job/details/{parent.id}")
            assert page.status_code == 200 and SECRET not in page.text
            assert 'data-job-action="replay"' in page.text and 'data-job-action="delete"' in page.text
            async with async_session_maker() as db, db.begin():
                await db.execute(
                    update(Job)
                    .filter_by(id=active.id)
                    .values(attempts=2, started_at=active.started_at + timedelta(seconds=1))
                )
            assert (await client.post(path, data=fields, follow_redirects=False)).status_code == 409
            claim = JobClaim.capture(await reload_job(active))
            assert claim.attempts == 2
            for job, operation in ((active, "cancel"), (disposable, "delete"), (parent, "replay")):
                path, fields = await confirmation(client, job, operation)
                assert (await client.post(path, data=fields, follow_redirects=False)).status_code == 303
            assert (await client.post(path, data=fields, follow_redirects=False)).status_code == 409
            with tenant_scope(tenant):
                late = await Job.objects.mark_done(active.id, {"late": True}, claim=claim)
                assert late.acknowledgement == OutcomeAck.CLAIM_LOST
            assert (await client.get(f"/admin/job/operate/delete?pks={parent.id}")).status_code == 409

        assert await reload_job(disposable) is None
        assert (await reload_job(active)).error == "Cancelled by operator"
        assert (await reload_job(parent)).payload == parent.payload
        async with async_session_maker() as db:
            child = (await db.scalars(select(Job).filter_by(tenant_id=tenant, status="pending"))).one()
            assert child.payload["retry_of_job_id"] == parent.id and child.initiated_by_user_id == user.id
            assert child.attempts == 0 and child.agent_task_id is None and child.task_run_id is None
        assert (await client.get(f"/admin/job/operate/delete?pks={parent.id}")).status_code == 409


async def test_live_and_retained_launch_evidence_blocks_even_previously_signed_changes():
    async with console() as (client, user, tenant):
        live = await seed(user, tenant, "done")
        history = await seed(user, tenant, "done")
        running = await seed(user, tenant, "running")
        path, fields = await confirmation(client, history, "delete")
        async with async_session_maker() as db, db.begin():
            db.add(
                AgentTask(
                    tenant_id=tenant,
                    name="Issued",
                    job_type="learn",
                    cron_expr="@once",
                    is_active=False,
                    launch_job_id=live.id,
                )
            )
            db.add_all([_receipt(tenant, history), _receipt(tenant, running)])
        async with async_session_maker() as db, db.begin_nested():
            with pytest.raises(RuntimeError, match="expected empty schedule store"):
                async with verified_launch_contraction(db):
                    pytest.fail("an issued launch was not empty")
        for job in (live, history):
            for action in ("replay", "delete"):
                assert (await client.get(f"/admin/job/operate/{action}?pks={job.id}")).status_code == 409
        assert (await client.post(path, data=fields, follow_redirects=False)).status_code == 409
        with tenant_scope(tenant), permission_scope(await _operator(user), is_owner=True):
            assert not await Job.objects.delete_manual_receipt(
                history.id, expected_operator_state=operator_stamp(history)
            )
            with pytest.raises(ValueError):
                await Job.objects.enqueue_replay(
                    history.id, initiated_by_user_id=user.id, expected_operator_state=operator_stamp(history)
                )
            assert not await Job.objects.cancel_running(
                JobClaim.capture(running), expected_operator_state=operator_stamp(running)
            )
        assert (await reload_job(running)).status == "running"
        assert (await reload_job(history)).result == history.result


async def test_parked_controls_keep_workspace_cursor_audit_and_usage_checks():
    async with console() as (client, user, tenant), console() as (_, other, foreign):
        local = await seed(user, tenant, "done")
        remote = await seed(other, foreign, "done")
        retained = await seed(user, tenant, "done")
        cursor = await seed(user, tenant, "done")
        audited = await seed(user, tenant, "done")
        metered = await seed(user, tenant, "done")
        path, fields = await confirmation(client, metered, "delete")
        with tenant_scope(tenant):
            async with async_session_maker() as db, db.begin():
                db.add_all([_receipt(tenant, retained), _receipt(tenant, local, "planner"), _receipt(foreign, local)])
                db.add(
                    MaintenanceSchedule(
                        tenant_id=tenant,
                        name="hourly-learn",
                        definition_hash=definition_hash("hourly-learn"),
                        enabled=False,
                        next_run_at=datetime.now(timezone.utc),
                        last_job_id=cursor.id,
                    )
                )
                db.add(
                    EntitlementUsage(
                        tenant_id=tenant, job_id=metered.id, capability="synthetic", plan="business", catalog_version=1
                    )
                )
                await ActionAuditEvent.objects.record_success(
                    session=db,
                    actor_kind="scheduler",
                    actor_id="scheduler",
                    action="scheduling.task_admit",
                    resource_kind="agent_task",
                    resource_id=audited.id,
                    job_id=audited.id,
                )
        async with without_schedules(seal=True, launches=True):
            await confirmation(client, local, "delete")
            assert (await client.get(f"/admin/job/operate/delete?pks={remote.id}")).status_code == 404
            for job in (retained, cursor, audited):
                for operation in ("replay", "delete"):
                    assert (await client.get(f"/admin/job/operate/{operation}?pks={job.id}")).status_code == 409
            assert (await client.post(path, data=fields, follow_redirects=False)).status_code == 409
            await confirmation(client, metered, "replay")
        async with async_session_maker() as db:
            assert await db.scalar(select(EntitlementUsage.job_id).filter_by(tenant_id=tenant)) == metered.id
            assert (
                await db.scalar(select(ActionAuditEvent.job_id).filter_by(tenant_id=tenant, job_id=audited.id))
                == audited.id
            )
        for job in (local, remote, retained, cursor, audited, metered):
            assert await reload_job(job) is not None


async def test_jobs_seal_alone_or_invalid_launch_check_never_opens_operations():
    async with console() as (client, user, tenant):
        job = await seed(user, tenant, "done")
        path, fields = await confirmation(client, job, "delete")
        async with without_schedules(seal=True):
            assert (await client.post(path, data=fields, follow_redirects=False)).status_code == 409
            with tenant_scope(tenant), permission_scope(await _operator(user), is_owner=True):
                assert await reload_job(job) is not None
                for condition in ("CHECK (true)", "CHECK (launch_job_id IS NULL) NOT VALID"):
                    async with async_session_maker() as db:
                        await db.execute(
                            text(f"ALTER TABLE t101_hold.agent_tasks ADD CONSTRAINT t101_no_launch {condition}")
                        )
                        assert await available_operations(db, job) == ()
                        await db.rollback()
        assert (await reload_job(job)).status == "done"
        await confirmation(client, job, "delete")


async def test_physical_drop_without_prior_launch_proof_refuses_operations():
    from app.models.planner import TaskPlanRevision, TaskRun
    from app.services.planner.canonical_tasks import CreateTask, task_service
    from tests.shared.maintenance_storage import contract_schedules

    async with console() as (_, user, tenant):
        manual = await seed(user, tenant, "done")
        issued = await seed(user, tenant, "done")
        with tenant_scope(tenant), permission_scope(await _operator(user), is_owner=True):
            task = await task_service.create(CreateTask(title="Issued run"))
            async with async_session_maker() as db:
                # A canonical run retains the initial job number independently of the job FK.
                db.add(
                    TaskPlanRevision(tenant_id=tenant, task_id=task.id, revision=1, definition_encrypted="synthetic")
                )
                await db.flush()
                db.add(
                    TaskRun(
                        tenant_id=tenant,
                        task_id=task.id,
                        revision=1,
                        manual_actor_id=user.id,
                        request_key="issued",
                        fingerprint="a" * 64,
                        status="done",
                        effective_at=issued.run_at,
                        admitted_inputs_encrypted="synthetic",
                        job_id=issued.id,
                    )
                )
                await db.flush()
                assert await available_operations(db, manual) == ("replay", "delete")
                assert await available_operations(db, issued) == ()
                point = await db.begin_nested()
                await contract_schedules(db)
                assert await available_operations(db, manual) == ()
                await point.rollback()
                assert await available_operations(db, manual) == ("replay", "delete")
                assert await available_operations(db, issued) == ()
                point = await db.begin_nested()
                async with verified_launch_contraction(db):
                    await contract_schedules(db)
                    assert await available_operations(db, manual) == ("replay", "delete")
                    assert await available_operations(db, issued) == ()
                    await point.rollback()
                    again = await db.begin_nested()
                    await contract_schedules(db)
                    assert await available_operations(db, manual) == ()
                    await again.rollback()
                assert await available_operations(db, manual) == ("replay", "delete")
                assert await available_operations(db, issued) == ()


@pytest.fixture
async def detail_records():
    from app.models import AgentScenario, BotAction, Platform, Source
    from app.types import PlatformType, SourceType

    async with console() as (client, user, tenant):
        async with async_session_maker() as db, db.begin():
            platform = await db.scalar(select(Platform.id).where(Platform.platform_type == PlatformType.VK))
            source = Source(
                tenant_id=tenant,
                platform_id=platform,
                name="Archive group",
                source_type=SourceType.GROUP,
                external_id="40215",
                params={},
            )
            scenario = AgentScenario(tenant_id=tenant, name="Archive methodology", base_prompt="Synthetic")
            db.add_all([source, scenario])
            await db.flush()
            action = BotAction(
                tenant_id=tenant, source_id=source.id, agent_scenario_id=scenario.id, capability="synthetic.preview"
            )
            db.add(action)
            await db.flush()

        yield client, tenant, source, scenario, action


async def _detail_page(client, identity, pk, marker):
    from bs4 import BeautifulSoup

    response = await client.get(f"/admin/{identity}/details/{pk}")
    assert response.status_code == 200 and response.url.path == f"/admin/{identity}/details/{pk}"
    body = BeautifulSoup(response.text, "html.parser")
    assert marker in body.get_text()
    return body


@pytest.mark.parametrize("identity", ["source", "agent-scenario", "bot-action"])
async def test_registered_details_survive_schedule_removal(detail_records, identity):
    import os

    from tests.shared.maintenance_storage import committed_contraction

    if not os.environ.get("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires a named disposable clone for committed removal")
    client, _, source, scenario, action = detail_records
    pk, marker = {
        "source": (source.id, source.name),
        "agent-scenario": (scenario.id, scenario.name),
        "bot-action": (action.id, action.capability),
    }[identity]
    await _detail_page(client, identity, pk, marker)
    async with committed_contraction():
        await _detail_page(client, identity, pk, marker)
    await _detail_page(client, identity, pk, marker)


async def test_issued_history_and_ledger_keep_explicit_origin(detail_records):
    from app.models import BotAction

    client, tenant, source, scenario, _ = detail_records
    async with async_session_maker() as db, db.begin():
        history = AgentTask(
            tenant_id=tenant,
            name="Issued schedule",
            job_type="analyze",
            cron_expr="@once",
            is_active=False,
            agent_scenario_id=scenario.id,
        )
        db.add(history)
        await db.flush()
        await seed_source_links(db, history.id, [source.id])
        origin = BotAction(tenant_id=tenant, agent_task_id=history.id, capability="retained.preview")
        db.add(origin)
        await db.flush()

    card = await _detail_page(client, "agent-task", history.id, history.name)
    assert card.select_one(f'a[href$="/admin/source/details/{source.id}"]')
    assert card.select_one(f'a[href$="/admin/agent-scenario/details/{scenario.id}"]')
    method = await _detail_page(client, "agent-scenario", scenario.id, scenario.name)
    assert method.select_one(f'[data-admin-related-inlines] a[href$="/admin/agent-task/details/{history.id}"]')
    ledger = await _detail_page(client, "bot-action", origin.id, origin.capability)
    assert history.name not in ledger.get_text()
    assert any(
        [cell.get_text(strip=True) for cell in row.select("td")] == ["Задача", str(history.id)]
        for row in ledger.select("table.admin-detail-table tbody tr")
    )


async def test_native_mappers_do_not_traverse_schedules():
    from app.models import AgentScenario, BotAction, Source

    for model in (AgentScenario, Source, BotAction):
        assert all(relation.mapper.class_ is not AgentTask for relation in model.__mapper__.relationships)


async def test_registered_schedule_list_and_csv_through_contraction(detail_records):
    import csv
    import os
    from io import StringIO

    from bs4 import BeautifulSoup

    from tests.shared.maintenance_storage import committed_contraction, observed_schedule_imports, observed_sql

    if not os.environ.get("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires a named disposable clone for committed removal")
    client, tenant, *_ = detail_records
    base = "/admin/agent-task"

    async def read(expected):
        response = await client.get(base + "/list?sortBy=name&sort=asc&search=Rehearsal")
        assert response.status_code == 200 and response.url.path == base + "/list"
        table = BeautifulSoup(response.text, "html.parser").select_one(".admin-list-scroll table")
        headers = [item.get_text(strip=True) for item in table.select("thead th")]
        name, dry = headers.index("Название"), headers.index("Тестовый прогон (dry-run)")
        cells = [[cell.get_text(strip=True) for cell in row.select("td")] for row in table.select("tbody tr")]
        rows = [(row[name], row[dry]) for row in cells if len(row) == len(headers)]
        assert rows == [(title, "Да" if flag else "Нет") for title, flag in expected]
        response = await client.get(base + "/export/csv")
        assert response.status_code == 200 and response.url.path == base + "/export/csv"
        records = csv.DictReader(StringIO(response.text))
        assert "dry_run" in records.fieldnames and "payload" not in records.fieldnames
        assert sorted((row["name"], row["dry_run"]) for row in records) == [
            (title, str(flag)) for title, flag in expected
        ]
        assert "hidden-payload" not in response.text and "hidden-payload" not in table.get_text()

    await read([])
    async with committed_contraction():
        from fastapi import FastAPI

        from app.admin.setup import setup_admin

        with observed_schedule_imports(managers=True) as imports, observed_sql() as statements:
            registered = setup_admin(FastAPI())._find_model_view("agent-task")
            assert registered.model is None
            await read([])
            assert (await client.get(base + "/details/71")).status_code == 404
            assert (await client.get(base + "/list?sortBy=payload")).status_code == 400
            assert (await client.get(base + "/list?pageSize=-1")).status_code == 400
        assert not imports
        assert not any("FROM t12_drill.agent_tasks" in sql for sql in statements)
    expected = [("Rehearsal A", False), ("Rehearsal B", True)]
    async with async_session_maker() as db, db.begin():
        for title, flag in reversed(expected):
            db.add(
                AgentTask(
                    tenant_id=tenant,
                    name=title,
                    job_type="collect",
                    cron_expr="@once",
                    dry_run=flag,
                    is_active=False,
                    payload={"private": "hidden-payload"},
                )
            )
    await read(expected)
    response = await client.get(base + "/list?sortBy=name&sort=desc&search=Rehearsal")
    assert response.status_code == 200 and response.text.index("Rehearsal B") < response.text.index("Rehearsal A")
    filtered = await client.get(base + "/list?search=Rehearsal%20B")
    assert "Rehearsal B" in filtered.text and "Rehearsal A" not in filtered.text
    assert (await client.get(base + "/details/2147483648")).status_code == 404


@pytest.mark.parametrize("change", ["user", "workspace", "membership", "role", "platform"])
async def test_operator_approval_cannot_outlive_active_grants(change):
    from app.models import PlatformRole, Tenant, TenantUser, WorkspaceRole

    async with console() as (_, user, tenant):
        actor = await _operator(user)
        job = await seed(user, tenant, "done")
        stamp = operator_stamp(job)
        with tenant_scope(tenant), permission_scope(actor, is_owner=True):
            async with async_session_maker() as db, db.begin():
                assert await available_operations(db, job) == ("replay", "delete")
                if change == "workspace":
                    row = await db.get(Tenant, tenant)
                elif change in ("role", "membership"):
                    row = await db.scalar(
                        select(TenantUser).filter_by(user_id=user.id, tenant_id=tenant, channel="web")
                    )
                else:
                    row = await db.get(User, user.id)
                if change in ("role", "platform"):
                    original = row.role_id
                    model, name = (WorkspaceRole, "viewer") if change == "role" else (PlatformRole, "user")
                    row.role_id = await db.scalar(select(model.id).filter_by(codename=name))
                else:
                    row.is_active = False
            try:
                assert not await Job.objects.delete_manual_receipt(job.id, expected_operator_state=stamp)
                assert (await reload_job(job)).status == "done"
            finally:
                async with async_session_maker() as db, db.begin():
                    target = await db.get(type(row), row.id)
                    if change in ("role", "platform"):
                        target.role_id = original
                    else:
                        target.is_active = True


async def test_operator_does_not_offer_actions_on_stale_or_missing_row():
    from sqlalchemy import delete

    async with console() as (_, user, tenant):
        job = await seed(user, tenant, "done")
        with tenant_scope(tenant), permission_scope(await _operator(user), is_owner=True):
            async with async_session_maker() as db:
                cached = await db.get(Job, job.id)
                async with async_session_maker() as writer, writer.begin():
                    await writer.execute(update(Job).filter_by(id=job.id).values(payload={"changed": True}))
                assert await available_operations(db, cached) == ()
                current = await reload_job(job)
                assert await available_operations(db, current) == ("replay", "delete")
                async with async_session_maker() as writer, writer.begin():
                    await writer.execute(delete(Job).filter_by(id=job.id))
                assert await available_operations(db, current) == ()


async def test_invalid_operator_ids_are_refused_before_sql():
    from types import SimpleNamespace

    from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql

    async with console() as (_, user, tenant):
        job = await seed(user, tenant, "done")
        with tenant_scope(tenant), permission_scope(await _operator(user), is_owner=True):
            async with async_session_maker() as db:
                with observed_schedule_imports() as imports, observed_sql() as statements:
                    for key in (True, 0, -1, 2**31):
                        snapshot = SimpleNamespace(**(vars(job) | {"id": key}))
                        assert await available_operations(db, snapshot) == ()
                        assert not await Job.objects.delete_manual_receipt(
                            key, expected_operator_state=operator_stamp(job)
                        )
                    assert not statements and not imports


@pytest.mark.parametrize("busy", ["membership", "grant"])
async def test_operator_admission_refuses_racing_role_changes(busy):
    import asyncio

    from app.core.access_catalog import resource_for
    from app.models import ModelType, Permission, PlatformRole, TenantUser
    from app.models.identity.role import role_permission
    from app.types import ActionType, PlatformRoleType

    async with console(PlatformRoleType.ADMIN) as (client, user, tenant):
        job = await seed(user, tenant, "done")
        path, fields = await confirmation(client, job, "delete")
        if busy == "membership":
            row = select(TenantUser.id).filter_by(user_id=user.id, tenant_id=tenant, channel="web").with_for_update()
        else:
            row = (
                select(role_permission.c.permission_id)
                .join(PlatformRole, PlatformRole.id == role_permission.c.role_id)
                .join(Permission, Permission.id == role_permission.c.permission_id)
                .join(ModelType, ModelType.id == Permission.model_type_id)
                .where(
                    PlatformRole.codename == "admin",
                    ModelType.resource_key == resource_for("job").key,
                    Permission.action_type == ActionType.DELETE,
                )
                .with_for_update(of=role_permission)
            )
        async with async_session_maker() as db:
            assert await db.scalar(row)
            async with asyncio.timeout(10):
                assert (await client.post(path, data=fields, follow_redirects=False)).status_code == 409
        assert (await reload_job(job)).status == "done"
        assert (await client.post(path, data=fields, follow_redirects=False)).status_code == 303
        assert await reload_job(job) is None


@pytest.mark.parametrize(("width", "theme"), [(390, "dark"), (390, "light"), (1440, "light"), (1440, "dark")])
async def test_schedule_list_and_keyboard_details_in_chromium(detail_records, width, theme):
    import os
    from urllib.parse import urlsplit

    from playwright.async_api import async_playwright, expect

    client, tenant, _, scenario, _ = detail_records
    async with async_session_maker() as db, db.begin():
        row = AgentTask(
            tenant_id=tenant,
            name="History only",
            job_type="analyze",
            cron_expr="@once",
            agent_scenario_id=scenario.id,
            is_active=False,
            dry_run=True,
        )
        db.add(row)
        await db.flush()
        details = f"/admin/agent-task/details/{row.id}"

    async def serve(route):
        request = route.request
        url = urlsplit(request.url)
        if (
            request.method != "GET"
            or url.netloc != "testserver"
            or not url.path.startswith(("/admin/agent-task/", "/admin/statics/", "/static/"))
        ):
            return await route.abort()
        response = await client.get(request.url)
        await route.fulfill(
            status=response.status_code,
            body=response.content,
            headers={"content-type": response.headers.get("content-type", "")},
        )

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        try:
            page = await browser.new_page(viewport={"width": width, "height": 850}, service_workers="block")
            page.set_default_timeout(8000)
            await page.route("**/*", serve)
            await page.add_init_script(f"localStorage.setItem('theme', '{theme}')")
            await page.goto("http://testserver/admin/agent-task/list?search=History")
            await expect(page.locator(".admin-console")).to_have_attribute("data-theme", theme)
            table = page.locator(".admin-list-scroll")
            headers = [title.strip() for title in await table.locator("thead th").all_text_contents()]
            index = headers.index("Тестовый прогон (dry-run)")
            await expect(table.locator("tbody tr td").nth(index)).to_have_text("Да")
            assert not await page.locator('a[href*="/agent-task/edit/"], a[href*="/action/run-now"]').count()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            link = table.locator(f'a[href$="{details}"]')
            await link.focus()
            await page.keyboard.press("Enter")
            await page.wait_for_url("**" + details)
            await expect(page.locator(".admin-detail-table")).to_contain_text(row.name)
            await expect(
                page.locator(f'.admin-detail-table a[href$="/agent-scenario/details/{scenario.id}"]')
            ).to_be_visible()
            await expect(page.get_by_role("link", name="Назад", exact=True)).to_be_visible()
        finally:
            await browser.close()
