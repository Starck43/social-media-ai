"""Canonical VK renewal through real ASGI, scheduler, worker and exact SQL vault.

Run only on an exclusively owned disposable PostgreSQL cluster. External HTTP
and notification delivery are replaced; application authorization, job writes,
fresh credentials, collection and durable claim/finalization are not mocked.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select, update

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs import dispatcher
from app.models import Job, Source, Tenant, TenantUser, User
from app.models.identity.user_credential import UserCredential
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskRun, TaskTrigger
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.social import vk_connections, vk_oauth
from app.services.social.vk_client import BaseClient
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_run_triggers import task_trigger_service
from app.utils.crypto import decrypt_secret, encrypt_secret
from tests.planner.test_p22_t41_task_pause_and_assignees_db import p22_t41_client
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]


@pytest.fixture
async def lane(workspace, vk_sources, monkeypatch):
    require_isolated_schema()
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "VK_APP_ID", "test-app")
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    tenant, owner, source = workspace.tenants[0].id, workspace.user.id, vk_sources[0]
    methods = ["groups.getById", "users.get", "wall.get"]
    async with async_session_maker() as db, db.begin():
        await db.execute(update(Tenant).where(Tenant.id == tenant).values(plan="pro"))
        await db.execute(update(Source).where(Source.id == source).values(owner_user_id=owner, external_id="-101"))
        rows = []
        for index in (1, 2):
            row = UserCredential(
                user_id=owner,
                platform="vk",
                kind="user_token",
                is_active=True,
                secret_encrypted=encrypt_secret(f"test-access-{index}"),
                refresh_secret_encrypted=encrypt_secret(f"test-refresh-{index}"),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                meta={
                    "refresh_available": True,
                    "vk_method_grants": methods,
                    "vk_method_scopes": {name: [] for name in methods},
                },
            )
            db.add(row)
            await db.flush()
            rows.append(row.id)
    pin, other = rows
    plan = {
        "bindings": [
            {
                "name": "wall",
                "resource_id": source,
                "capability": "vk.posts.read",
                "vk_access": {"mode": "user", "credential_id": pin},
            }
        ],
        "steps": [{"name": "collect", "operation": "social.collect", "bindings": ["wall"], "max_items": 2}],
        "trigger": {"type": "schedule", "cron": "* * * * *", "timezone": "UTC"},
    }
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic silent VK renewal"))
        ref = await execution_plan_service.publish(task.id, task.version, json.dumps(plan))
    case = SimpleNamespace(
        tenant=tenant,
        owner=owner,
        task=task.id,
        ref=ref,
        pin=pin,
        other=other,
        source=source,
        scope=workspace.scope,
        refresh=[],
        reads=[],
        during=None,
        plan=plan,
    )

    async def post(form):
        assert form["grant_type"] == "refresh_token" and form["refresh_token"] == "test-refresh-1"
        case.refresh.append(pin)
        # Separate PostgreSQL connection: exact pending claim is already
        # committed, and no admission/worker SHARE lock blocks owner FOR UPDATE.
        async with async_session_maker() as db, db.begin():
            await db.scalar(select(User.id).where(User.id == owner).with_for_update(nowait=True))
            stored = await db.get(UserCredential, pin)
            assert stored.meta["refresh_attempt"]["state"] == "pending"
            if case.during:
                await case.during(db, stored)
        return {"access_token": "test-rotated", "refresh_token": "test-next", "expires_in": 3600}

    async def vk_http(_client, method, params, **kwargs):
        assert kwargs.get("form_data") is True
        assert params["access_token"] in {"test-access-1", "test-rotated"}
        case.reads.append((method, params["access_token"]))
        assert method == "wall.get"
        return {"response": {"count": 0, "items": []}}

    async def no_delivery(*args, **kwargs):
        return None

    monkeypatch.setattr(vk_oauth, "_post_form", post)
    monkeypatch.setattr(BaseClient, "_make_request", vk_http)
    monkeypatch.setattr(dispatcher, "_notify_canonical_run", no_delivery)
    return case


async def _expire(lane):
    # Simulate a second, more recently updated valid credential on this account.
    # The original selected row is expired, not implicitly replaced.
    now = datetime.now(timezone.utc)
    async with async_session_maker() as db, db.begin():
        await db.execute(
            update(UserCredential)
            .where(UserCredential.id == lane.pin)
            .values(expires_at=now - timedelta(hours=2), updated_at=now - timedelta(days=1))
        )
        await db.execute(update(UserCredential).where(UserCredential.id == lane.other).values(updated_at=now))


async def _manual(lane, key, client):
    with lane.scope():
        return await client.post(
            f"/web/tasks/{lane.task}/run",
            data={"_csrf": "test-form-token", "expected_revision": str(lane.ref.revision), "request_key": key},
            headers={"accept": "application/json"},
        )


async def _run_job(lane, job_id):
    with tenant_scope(lane.tenant):
        job = await JobManager.claim_job(job_id)
        assert job is not None
        assert (await dispatcher._execute_claimed(job))["status"] == "done"


async def _assert_rotated(lane):
    async with async_session_maker() as db:
        first = await db.get(UserCredential, lane.pin)
        second = await db.get(UserCredential, lane.other)
        assert first.reveal() == "test-rotated" and decrypt_secret(first.refresh_secret_encrypted) == "test-next"
        assert not first.meta.get("refresh_attempt")
        assert (
            second.reveal() == "test-access-2" and decrypt_secret(second.refresh_secret_encrypted) == "test-refresh-2"
        )
        assert not second.meta.get("refresh_attempt")


@pytest.mark.parametrize("state", ["renewable", "no_secret", "pending", "failed", "no_method"])
async def test_manage_tab_uses_real_refresh_presence_without_renewing(lane, p22_t41_client, state):
    from app.services.workspace.task_surface import canonical_task_actions

    await _expire(lane)
    async with async_session_maker() as db, db.begin():
        pin = await db.get(UserCredential, lane.pin)
        if state == "no_secret":
            pin.refresh_secret_encrypted = ""
        elif state == "pending":
            pin.meta = {**pin.meta, "refresh_attempt": {"state": "pending"}}
        elif state == "failed":
            pin.meta = {**pin.meta, "refresh_failed_at": datetime.now(timezone.utc).isoformat()}
        elif state == "no_method":
            pin.meta = {**pin.meta, "vk_method_grants": ["users.get"]}
        before = (pin.meta, pin.expires_at, pin.refresh_secret_encrypted)

    visible = state == "renewable"
    with lane.scope():
        for embedded in ("0", "1"):
            page = await p22_t41_client.get(f"/web/tasks/{lane.task}?tab=manage&embedded={embedded}")
            assert page.status_code == 200
            assert ("data-task-run-form" in page.text) is visible
            if visible:
                assert f'name="expected_revision" value="{lane.ref.revision}"' in page.text
            assert "test-refresh-" not in page.text and "test-access-" not in page.text
        with vk_connections.without_vk_renewal():
            strict = await canonical_task_actions(lane.task)
        assert all(item["reference"] != "run" for item in strict["actions"])
    assert lane.refresh == [] and lane.reads == []
    async with async_session_maker() as db:
        pin = await db.get(UserCredential, lane.pin)
        assert (pin.meta, pin.expires_at, pin.refresh_secret_encrypted) == before
        assert await db.scalar(select(Job.id).where(Job.tenant_id == lane.tenant)) is None


async def test_expired_manual_button_rotates_only_its_pin(lane, p22_t41_client):
    await _expire(lane)
    response = await _manual(lane, "manual", p22_t41_client)
    assert response.status_code == 200, response.text
    result = response.json()
    repeat = await _manual(lane, "manual", p22_t41_client)
    assert repeat.json()["replayed"] and repeat.json()["run_id"] == result["run_id"]
    await _run_job(lane, result["job_id"])
    assert lane.refresh == [lane.pin] and lane.reads == [("wall.get", "test-rotated")]
    await _assert_rotated(lane)


async def test_due_after_previous_success_uses_new_receipt_and_one_job(lane, p22_t41_client):
    with lane.scope():
        trigger = await task_trigger_service.configure(
            lane.task, revision=lane.ref.revision, expected_version=lane.ref.task_version, enabled=True
        )
    first = await _manual(lane, "prior", p22_t41_client)
    assert first.status_code == 200, first.text
    await _run_job(lane, first.json()["job_id"])
    assert lane.reads == [("wall.get", "test-access-1")] and not lane.refresh
    due = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=1)
    async with async_session_maker() as db, db.begin():
        assert (await db.get(TaskRun, first.json()["run_id"])).status == "done"
        await db.execute(update(TaskTrigger).where(TaskTrigger.id == trigger.trigger_id).values(next_due_at=due))
    await _expire(lane)
    with tenant_scope(lane.tenant):
        assert (await task_trigger_service.tick(lane.tenant, due)) == {"due": 1, "enqueued": 1, "failed": 0}
        assert (await task_trigger_service.tick(lane.tenant, due)) == {"due": 0, "enqueued": 0, "failed": 0}
    async with async_session_maker() as db:
        receipt = (
            await db.scalars(
                select(TaskRun).where(
                    TaskRun.task_id == lane.task, TaskRun.trigger_id == trigger.trigger_id, TaskRun.occurrence_at == due
                )
            )
        ).one()
        assert receipt.id != first.json()["run_id"] and receipt.job_id != first.json()["job_id"]
        assert (await db.scalars(select(Job.id).where(Job.task_run_id == receipt.id))).one() == receipt.job_id
        assert (await db.get(TaskTrigger, trigger.trigger_id)).next_due_at > due
    await _run_job(lane, receipt.job_id)
    assert lane.refresh == [lane.pin] and lane.reads == [("wall.get", "test-access-1"), ("wall.get", "test-rotated")]
    await _assert_rotated(lane)


async def test_credential_expires_between_enqueue_and_worker(lane, p22_t41_client):
    response = await _manual(lane, "worker", p22_t41_client)
    assert response.status_code == 200 and not lane.refresh
    await _expire(lane)
    await _run_job(lane, response.json()["job_id"])
    assert lane.refresh == [lane.pin] and lane.reads == [("wall.get", "test-rotated")]
    await _assert_rotated(lane)


@pytest.mark.parametrize(
    "change",
    ["membership", "credential", "source_owner", "new_revision", "missing_refresh", "lost_response", "methods"],
)
async def test_denied_or_ambiguous_never_queues_or_falls_back(lane, p22_t41_client, change, monkeypatch):
    await _expire(lane)

    async def revoke(db, row):
        if change == "membership":
            await db.execute(
                update(TenantUser)
                .where(TenantUser.user_id == lane.owner, TenantUser.tenant_id == lane.tenant)
                .values(is_active=False)
            )
        elif change == "credential":
            row.is_active = False
        elif change == "new_revision":
            changed = json.loads(json.dumps(lane.plan))
            changed["bindings"][0]["vk_access"]["credential_id"] = lane.other
            await execution_plan_service.publish(lane.task, lane.ref.task_version, json.dumps(changed), session=db)
        else:
            await db.execute(
                update(Source).where(Source.id == lane.source).values(params={"token_owner": lane.owner + 1})
            )

    if change in {"membership", "credential", "source_owner", "new_revision"}:
        lane.during = revoke
    elif change == "lost_response":

        async def consumed_no_reply(form):
            assert form["refresh_token"] == "test-refresh-1"
            lane.refresh.append(lane.pin)
            raise TimeoutError("synthetic response lost")

        monkeypatch.setattr(vk_oauth, "_post_form", consumed_no_reply)
    else:
        async with async_session_maker() as db, db.begin():
            row = await db.get(UserCredential, lane.pin)
            if change == "missing_refresh":
                row.refresh_secret_encrypted = None
                row.meta = {**row.meta, "refresh_available": False}
            else:
                row.meta = {**row.meta, "vk_method_grants": ["wall.get"]}
    result = await _manual(lane, "negative", p22_t41_client)
    assert result.status_code in {403, 404, 409} and not lane.reads
    if change == "lost_response":
        again = await _manual(lane, "not-replayed", p22_t41_client)
        assert again.status_code == 409
    assert lane.refresh == ([] if change in {"methods", "missing_refresh"} else [lane.pin])
    async with async_session_maker() as db:
        assert not await db.scalar(select(func.count()).select_from(TaskRun).where(TaskRun.task_id == lane.task))
        assert not await db.scalar(select(func.count()).select_from(Job).where(Job.tenant_id == lane.tenant))
        assert (await db.get(UserCredential, lane.other)).reveal() == "test-access-2"
        if change == "lost_response":
            assert (await db.get(UserCredential, lane.pin)).meta["refresh_attempt"]["state"] == "failed"


async def test_authorization_projection_exposes_presence_not_ciphertext(lane):
    from app.services.social.vk_access import VKSelection

    projected = {"id", "user_id", "is_active", "expires_at", "meta", "has_refresh_secret"}
    selection = VKSelection("user", lane.pin)
    with lane.scope():
        _, ordinary = await vk_connections._snapshot(selection, tenant_id=lane.tenant, actor_id=lane.owner)
        assert set(ordinary._mapping) == projected - {"has_refresh_secret"}
        _, vault_status = await vk_connections._snapshot(
            selection, tenant_id=lane.tenant, actor_id=lane.owner, include_refresh_status=True
        )
        assert set(vault_status._mapping) == projected and vault_status.has_refresh_secret is True
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(UserCredential).where(UserCredential.id == lane.pin).values(refresh_secret_encrypted="")
            )
        _, missing = await vk_connections._snapshot(
            selection, tenant_id=lane.tenant, actor_id=lane.owner, include_refresh_status=True
        )
        assert set(missing._mapping) == projected and missing.has_refresh_secret is False


async def test_inspection_of_expired_pin_never_rotates(lane):
    await _expire(lane)
    with lane.scope(), pytest.raises(ValueError):
        await execution_plan_service.preview(lane.task, json.dumps(lane.plan))
    assert lane.refresh == [] and lane.reads == []


async def test_concurrent_tick_defers_live_claim_without_consuming_due(lane, monkeypatch):
    with lane.scope():
        trigger = await task_trigger_service.configure(
            lane.task, revision=lane.ref.revision, expected_version=lane.ref.task_version, enabled=True
        )
    due = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=1)
    async with async_session_maker() as db, db.begin():
        await db.execute(update(TaskTrigger).where(TaskTrigger.id == trigger.trigger_id).values(next_due_at=due))
    await _expire(lane)
    entered, release = asyncio.Event(), asyncio.Event()
    post = vk_oauth._post_form

    async def hold(form):
        result = await post(form)
        entered.set()
        await asyncio.wait_for(release.wait(), 15)
        return result

    monkeypatch.setattr(vk_oauth, "_post_form", hold)
    with tenant_scope(lane.tenant):
        first = asyncio.create_task(task_trigger_service.tick(lane.tenant, due))
        try:
            await asyncio.wait_for(entered.wait(), 10)
            assert await asyncio.wait_for(task_trigger_service.tick(lane.tenant, due), 5) == {
                "due": 1,
                "enqueued": 0,
                "failed": 0,
            }
            async with async_session_maker() as db:
                assert (await db.get(TaskTrigger, trigger.trigger_id)).next_due_at == due
                assert not await db.scalar(select(TaskRun.id).where(TaskRun.task_id == lane.task))
        finally:
            release.set()
            first_result = await first
        assert first_result == {"due": 1, "enqueued": 1, "failed": 0}
        assert await task_trigger_service.tick(lane.tenant, due) == {"due": 0, "enqueued": 0, "failed": 0}
    async with async_session_maker() as db:
        run = (await db.scalars(select(TaskRun).where(TaskRun.task_id == lane.task))).one()
        assert run.trigger_id == trigger.trigger_id and run.occurrence_at == due
        assert (await db.scalars(select(Job.id).where(Job.task_run_id == run.id))).one() == run.job_id
    await _run_job(lane, run.job_id)
    assert lane.refresh == [lane.pin] and lane.reads == [("wall.get", "test-rotated")]


@pytest.mark.parametrize("second_denied", [False, True])
async def test_two_pin_concurrent_ticks_distinguish_pending_from_permanent_denial(lane, monkeypatch, second_denied):
    async with async_session_maker() as db, db.begin():
        base = await db.get(Source, lane.source)
        sibling = Source(
            tenant_id=lane.tenant,
            platform_id=base.platform_id,
            name="Second synthetic VK source",
            external_id="-102",
            source_type=base.source_type,
            owner_user_id=lane.owner,
            params={},
            is_active=True,
        )
        db.add(sibling)
        await db.flush()
        sibling_id = sibling.id
    plan = json.loads(json.dumps(lane.plan))
    plan["bindings"].append(
        {
            **plan["bindings"][0],
            "name": "second",
            "resource_id": sibling_id,
            "vk_access": {"mode": "user", "credential_id": lane.other},
        }
    )
    plan["steps"][0]["bindings"].append("second")
    with lane.scope():
        ref = await execution_plan_service.publish(lane.task, lane.ref.task_version, json.dumps(plan))
        trigger = await task_trigger_service.configure(
            lane.task, revision=ref.revision, expected_version=ref.task_version, enabled=True
        )
    due = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=1)
    async with async_session_maker() as db, db.begin():
        await db.execute(update(TaskTrigger).where(TaskTrigger.id == trigger.trigger_id).values(next_due_at=due))
        await db.execute(
            update(UserCredential)
            .where(UserCredential.id.in_((lane.pin, lane.other)))
            .values(expires_at=due - timedelta(hours=2))
        )
    entered, release = asyncio.Event(), asyncio.Event()
    loser_preflight, let_loser_contend = asyncio.Event(), asyncio.Event()
    first_post = vk_oauth._post_form
    exact_renew = vk_oauth.renew_pinned_access
    contenders = []

    async def align_after_both_preflights(owner, pin):
        name = asyncio.current_task().get_name()
        contenders.append((name, pin))
        if pin == lane.pin:
            if name == "winner":
                await asyncio.wait_for(loser_preflight.wait(), 8)
            else:
                loser_preflight.set()
                await asyncio.wait_for(let_loser_contend.wait(), 10)
        return await exact_renew(owner, pin)

    async def provider(form):
        if form["refresh_token"] == "test-refresh-1":
            result = await first_post(form)
            entered.set()
            await asyncio.wait_for(release.wait(), 15)
            return result
        assert form["refresh_token"] == "test-refresh-2"
        assert release.is_set()
        async with async_session_maker() as db, db.begin():
            await db.scalar(select(User.id).where(User.id == lane.owner).with_for_update(nowait=True))
            assert (await db.get(UserCredential, lane.other)).meta["refresh_attempt"]["state"] == "pending"
        lane.refresh.append(lane.other)
        return {"access_token": "test-rotated", "refresh_token": "test-next-2", "expires_in": 3600}

    monkeypatch.setattr(vk_oauth, "_post_form", provider)
    monkeypatch.setattr(vk_oauth, "renew_pinned_access", align_after_both_preflights)
    with tenant_scope(lane.tenant):
        first = asyncio.create_task(task_trigger_service.tick(lane.tenant, due), name="winner")
        second = asyncio.create_task(task_trigger_service.tick(lane.tenant, due), name="loser")
        try:
            await asyncio.wait_for(entered.wait(), 10)
            if second_denied:
                async with async_session_maker() as db, db.begin():
                    denied_row = await db.get(UserCredential, lane.other)
                    denied_row.meta = {**denied_row.meta, "refresh_available": False}
                    denied_row.refresh_secret_encrypted = None
            let_loser_contend.set()
            assert await asyncio.wait_for(second, 5) == {"due": 1, "enqueued": 0, "failed": int(second_denied)}
            async with async_session_maker() as db:
                next_due = (await db.get(TaskTrigger, trigger.trigger_id)).next_due_at
                if second_denied:
                    assert next_due > due
                else:
                    assert next_due == due
                assert not await db.scalar(select(TaskRun.id).where(TaskRun.task_id == lane.task))
                assert (await db.get(UserCredential, lane.pin)).meta["refresh_attempt"]["state"] == "pending"
                assert not (await db.get(UserCredential, lane.other)).meta.get("refresh_attempt")
                assert lane.refresh == [lane.pin]
        finally:
            let_loser_contend.set()
            release.set()
            first_result = await first
            await second
        assert sorted(contenders) == sorted(
            [("winner", lane.pin), ("loser", lane.pin)] + ([] if second_denied else [("winner", lane.other)])
        )
        assert first_result == {"due": 1, "enqueued": int(not second_denied), "failed": 0}
        assert await task_trigger_service.tick(lane.tenant, due) == {"due": 0, "enqueued": 0, "failed": 0}
    async with async_session_maker() as db:
        runs = (await db.scalars(select(TaskRun).where(TaskRun.task_id == lane.task))).all()
        if second_denied:
            assert runs == []
            assert not await db.scalar(select(Job.id).where(Job.tenant_id == lane.tenant))
            assert lane.refresh == [lane.pin] and not lane.reads
            return
        (run,) = runs
        assert run.trigger_id == trigger.trigger_id and run.occurrence_at == due
        assert (await db.scalars(select(Job.id).where(Job.task_run_id == run.id))).one() == run.job_id
    await _run_job(lane, run.job_id)
    assert lane.refresh == [lane.pin, lane.other]
    assert lane.reads == [("wall.get", "test-rotated"), ("wall.get", "test-rotated")]


async def test_draft_publish_and_run_does_not_renew_an_unsaved_selection(lane):
    await _expire(lane)
    with lane.scope(), pytest.raises((ValueError, PermissionError)):
        await task_run_service.publish_and_admit_manual(
            lane.task, expected_version=lane.ref.task_version, raw_json=json.dumps(lane.plan), request_key="atomic"
        )
    with lane.scope():
        assert await execution_plan_service.get_reference(lane.task) == lane.ref
    assert not lane.refresh and not lane.reads


async def test_different_collect_cannot_refresh_cached_only_pin(lane):
    # Publish two legitimate bindings while both are valid; then expire only
    # the cached binding. The other collect is not permission to renew this pin.
    plan = json.loads(json.dumps(lane.plan))
    sibling = {**plan["bindings"][0], "name": "other", "vk_access": {"mode": "user", "credential_id": lane.other}}
    plan["bindings"].append(sibling)
    plan["steps"] = [
        {"name": "readcache", "operation": "social.cached", "bindings": ["wall"], "max_items": 2},
        {"name": "collect", "operation": "social.collect", "bindings": ["other"], "max_items": 2},
    ]
    with lane.scope():
        ref = await execution_plan_service.publish(lane.task, lane.ref.task_version, json.dumps(plan))
    await _expire(lane)
    with lane.scope(), pytest.raises((ValueError, PermissionError)):
        await task_run_service.admit_manual(lane.task, expected_revision=ref.revision, request_key="mixed")
    assert not lane.refresh and not lane.reads


async def test_expiry_after_worker_preflight_refreshes_before_pending_vk_request(lane, p22_t41_client, monkeypatch):
    from app.services.social import vk_task_access

    real = vk_task_access.selected_request_token
    calls = []

    async def expire_at_request(method):
        calls.append(method)
        if len(calls) == 1:
            await _expire(lane)
        return await real(method)

    monkeypatch.setattr(vk_task_access, "selected_request_token", expire_at_request)
    response = await _manual(lane, "outbound", p22_t41_client)
    assert response.status_code == 200 and not lane.refresh
    await _run_job(lane, response.json()["job_id"])
    assert calls == ["wall.get"] and lane.refresh == [lane.pin] and lane.reads == [("wall.get", "test-rotated")]
