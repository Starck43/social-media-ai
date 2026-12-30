"""Local PG: real canonical task worker consumes an explicit synthetic share grant.

No provider reader is installed; persisted direct-mail history is the only input.
The fixture's owner controls the workspace and positive grant.
"""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import func, select

from app.api.v2 import tasks as api
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION
from app.jobs.claim_outcomes import JobClaimLostError
from app.jobs.dispatcher import _execute_claimed
from app.models import (
    Job,
    SharedContactProfile,
    TenantUser,
    UnifiedMessage,
    WorkspaceConnection,
    WorkspaceConnectionSecret,
)
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskRun
from app.schemas.work_tasks import PlanPublication, WorkTaskCreate
from app.services.communications.history_intake import history_binding, history_reader_scope
from app.services.communications.ingest import IngestMessageInput, ingest
from app.services.contacts.manual_create import create_manual_contact
from app.services.contacts.shared_profiles import (
    grant_shared_profile,
    preview_shared_profile,
    projected_shared_profiles,
    revoke_shared_profile,
)
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def settings_fixture(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PII_INDEX_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "CONTACT_PROFILE_SHARING_ENABLED", True)


async def _prepare_grant(tenant, owner, suffix=""):
    mailbox = f"owner{suffix}@example.invalid"
    peer = f"peer{suffix}@example.invalid"
    target = await create_manual_contact(workspace_id=tenant, name=f"Chosen{suffix}")
    async with async_session_maker.begin() as session:
        connection = WorkspaceConnection(
            tenant_id=tenant,
            owner_user_id=owner.id,
            platform="email",
            provider_id="mailru_mail",
            auth_method="app_password",
            schema_version=CATALOG_VERSION,
            label="Synthetic",
            account_key=mailbox,
            state="verified",
            is_active=True,
            config={
                "account_login": mailbox,
                "imap_folders": ["INBOX"],
                "history_intake": {
                    "active": True,
                    "owner_user_id": owner.id,
                    "account_key": mailbox,
                    "grant_id": str(uuid4()),
                    "folders": ["INBOX"],
                },
                "imap_sync_state": {"INBOX": {"uidvalidity": 7, "last_uid": 9}},
            },
        )
        session.add(connection)
        await session.flush()
        session.add(WorkspaceConnectionSecret(connection_id=connection.id, secret_encrypted="synthetic-unused"))
        binding = history_binding(connection)
        connection.config = {
            **connection.config,
            "history_cursor": {"account": binding.account_pin, "binding": binding.digest},
        }
        result = await ingest(
            session,
            IngestMessageInput(
                connection_id=connection.id,
                channel="email",
                original_id="INBOX:7:9",
                direction="inbound",
                sent_at=datetime.now(timezone.utc),
                sender=peer,
                recipient=mailbox,
                participants=(peer, mailbox),
                content_hash="sha256:" + "1" * 64,
            ),
        )
        message_id, source_id, connection_id = result.message.id, result.contact_id, connection.id
        assert source_id != target
    async with async_session_maker.begin() as session:
        preview = await preview_shared_profile(session, message_id=message_id, contact_id=target)
        ref = await grant_shared_profile(
            session, workspace_id=tenant, message_id=message_id, contact_id=target, preview_snapshot=preview["snapshot"]
        )
        assert await projected_shared_profiles(session, target) == []
    return target, source_id, connection_id, message_id, ref


def _plan(connection, ref):
    connections = connection if isinstance(connection, list) else [connection]
    refs = ref if isinstance(ref, list) else [ref]
    return {
        "steps": [
            {
                "name": "read",
                "operation": "messages.read_connected",
                "account_scope": "selected",
                "connection_ids": connections,
            },
            {
                "name": "adopt",
                "operation": "contacts.adopt_profiles",
                "inputs": {"messages": ["read"]},
                "parameters": {"grant_refs": refs},
            },
        ],
        "bindings": [],
        "trigger": {"type": "schedule", "cron": "0 9 * * *", "timezone": "Europe/Moscow"},
    }


@pytest.mark.parametrize("revoke_before_run", [False, True])
async def test_canonical_adoption_uses_grant_not_implicit_profile_merge(personal_world, revoke_before_run):
    require_isolated_schema()
    tenant = personal_world.tenants[0].id
    owner = personal_world.users[0]
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        target, source, connection, message_id, ref = await _prepare_grant(tenant, owner)
        task = await api.create_task(WorkTaskCreate(title="Synthetic profile adoption"))
        await api.publish_plan(PlanPublication(plan=_plan(connection, ref), expected_version=task.version), task.id)
        receipt = await api.run_task(task.id, "local-t184")
        replay = await api.run_task(task.id, "local-t184")
        assert replay.run_id == receipt.run_id
        if revoke_before_run:
            async with async_session_maker.begin() as session:
                await revoke_shared_profile(session, workspace_id=tenant, grant_id=ref)
    with history_reader_scope():
        job = await JobManager.claim_job(receipt.job_id)
        assert job is not None
        result = await _execute_claimed(job)
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        async with async_session_maker.begin() as session:
            message = await session.get(UnifiedMessage, message_id)
            assert (message.contact_id, message.connection_id) == (source, connection)
            profiles = await projected_shared_profiles(session, target)
            run = await session.get(TaskRun, receipt.run_id)
            if revoke_before_run:
                assert result["status"] != "done"
                assert profiles == []
            else:
                assert result["status"] == "done"
                assert profiles == [
                    {"kind": "email", "value": "peer@example.invalid", "verified": False, "workspace_shared": True}
                ]
                assert run.result["steps"]["adopt"] == {"status": "done", "count": 1}
                assert ref not in str(run.result)
                assert "peer@example.invalid" not in str(run.result)


async def _pending_grants(session, tenant, refs):
    rows = await session.scalars(
        select(SharedContactProfile).where(
            SharedContactProfile.tenant_id == tenant,
            SharedContactProfile.ref.in_(refs),
        )
    )
    states = {row.ref: row.state for row in rows}
    assert states == {ref: "pending" for ref in refs}


async def _run_counts(session, tenant):
    return (
        await session.scalar(select(func.count()).select_from(TaskRun).where(TaskRun.tenant_id == tenant)),
        await session.scalar(select(func.count()).select_from(Job).where(Job.tenant_id == tenant)),
    )


@pytest.mark.parametrize("unsupported", ["unpinned", "telegram"])
async def test_mixed_selected_scope_is_refused_before_queuing(personal_world, unsupported):
    require_isolated_schema()
    tenant = personal_world.tenants[0].id
    owner = personal_world.users[0]
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        target, _, direct, _, ref = await _prepare_grant(tenant, owner)
        async with async_session_maker.begin() as session:
            key = "extra@example.invalid"
            config = {"account_login": key, "imap_folders": ["INBOX"]}
            if unsupported == "telegram":
                config["history_intake"] = {
                    "active": True,
                    "owner_user_id": owner.id,
                    "account_key": key,
                    "grant_id": str(uuid4()),
                    "chat_id": -102,
                }
            extra = WorkspaceConnection(
                tenant_id=tenant,
                owner_user_id=owner.id,
                platform="telegram" if unsupported == "telegram" else "email",
                provider_id="telegram" if unsupported == "telegram" else "mailru_mail",
                auth_method="bot_token" if unsupported == "telegram" else "app_password",
                schema_version=CATALOG_VERSION,
                label="Synthetic unsupported account",
                account_key=key,
                state="verified",
                is_active=True,
                config=config,
            )
            session.add(extra)
            await session.flush()
            extra_id = extra.id
            baseline = await _run_counts(session, tenant)
        task = await api.create_task(WorkTaskCreate(title="Mixed synthetic profile scope"))
        with pytest.raises(HTTPException):
            await api.publish_plan(
                PlanPublication(
                    plan=_plan([direct, extra_id], ref),
                    expected_version=task.version,
                    launch_request_key="mixed-t184",
                ),
                task.id,
            )
        async with async_session_maker.begin() as session:
            assert await _run_counts(session, tenant) == baseline
            await _pending_grants(session, tenant, [ref])
            assert await projected_shared_profiles(session, target) == []


async def test_previously_published_scope_rechecked_during_admission(personal_world):
    require_isolated_schema()
    tenant = personal_world.tenants[0].id
    owner = personal_world.users[0]
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        target, _, direct, _, ref = await _prepare_grant(tenant, owner)
        _, _, extra, _, extra_ref = await _prepare_grant(tenant, owner, "2")
        task = await api.create_task(WorkTaskCreate(title="Rebound synthetic profile scope"))
        await api.publish_plan(
            PlanPublication(plan=_plan([direct, extra], ref), expected_version=task.version), task.id
        )
        async with async_session_maker.begin() as session:
            row = await session.get(WorkspaceConnection, extra)
            row.config = {"account_login": row.account_key, "imap_folders": ["INBOX"]}
            baseline = await _run_counts(session, tenant)
        with pytest.raises(HTTPException):
            await api.run_task(task.id, "rebound-t184")
        async with async_session_maker.begin() as session:
            assert await _run_counts(session, tenant) == baseline
            await _pending_grants(session, tenant, [ref, extra_ref])
            assert await projected_shared_profiles(session, target) == []


async def test_second_grant_failure_rolls_back_real_first_writer(personal_world, monkeypatch):
    from app.services.contacts import shared_profiles

    require_isolated_schema()
    tenant = personal_world.tenants[0].id
    owner = personal_world.users[0]
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        first, _, connection, _, ref = await _prepare_grant(tenant, owner)
        second, _, extra, _, extra_ref = await _prepare_grant(tenant, owner, "2")
        task = await api.create_task(WorkTaskCreate(title="Atomic synthetic profile adoption"))
        await api.publish_plan(
            PlanPublication(plan=_plan([connection, extra], [ref, extra_ref]), expected_version=task.version), task.id
        )
        receipt = await api.run_task(task.id, "atomic-t184")
    actual = shared_profiles.apply_shared_contact_profile
    applied = []

    async def fail_second(session, **kwargs):
        if kwargs["grant_id"] == extra_ref:
            assert applied == [ref]
            raise shared_profiles.ShareUnavailable("profile_unavailable")
        result = await actual(session, **kwargs)
        assert result["status"] == "applied"
        applied.append(kwargs["grant_id"])
        return result

    monkeypatch.setattr(shared_profiles, "apply_shared_contact_profile", fail_second)
    with history_reader_scope():
        job = await JobManager.claim_job(receipt.job_id)
        assert job is not None
        result = await _execute_claimed(job, allow_retry=False)
    assert applied == [ref]
    assert result["status"] != "done"
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        async with async_session_maker.begin() as session:
            await _pending_grants(session, tenant, [ref, extra_ref])
            assert await projected_shared_profiles(session, first) == []
            assert await projected_shared_profiles(session, second) == []
            run = await session.get(TaskRun, receipt.run_id)
            assert (run.result or {}).get("steps", {}).get("adopt", {}).get("status") != "done"
            assert ref not in str(run.result) and extra_ref not in str(run.result)


@pytest.mark.parametrize("loss", ["claim", "membership", "binding"])
async def test_authority_loss_after_read_fences_writer(personal_world, monkeypatch, loss):
    from app.services import task_run_worker
    from app.services.contacts import shared_profiles

    require_isolated_schema()
    tenant = personal_world.tenants[0].id
    owner = personal_world.users[0]
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        target, source, connection, message_id, ref = await _prepare_grant(tenant, owner)
        task = await api.create_task(WorkTaskCreate(title="Synthetic adoption fence"))
        await api.publish_plan(PlanPublication(plan=_plan(connection, ref), expected_version=task.version), task.id)
        receipt = await api.run_task(task.id, f"loss-{loss}")
    actual = task_run_worker._perform_step
    mutation = []
    writer_calls = []

    async def change_after_read(session, run, plan, methodology, step, outputs, search=None):
        if step.operation == "contacts.adopt_profiles":
            assert outputs["read"]
            async with async_session_maker.begin() as separate:
                if loss == "claim":
                    row = await separate.get(Job, receipt.job_id)
                    row.attempts += 1
                elif loss == "membership":
                    row = await separate.scalar(
                        select(TenantUser).where(TenantUser.tenant_id == tenant, TenantUser.user_id == owner.id)
                    )
                    row.is_active = False
                else:
                    row = await separate.get(WorkspaceConnection, connection)
                    row.config = {
                        **row.config,
                        "history_intake": {**row.config["history_intake"], "grant_id": str(uuid4())},
                    }
            mutation.append(loss)
        return await actual(session, run, plan, methodology, step, outputs, search)

    async def unexpected_writer(*args, **kwargs):
        writer_calls.append(True)
        raise AssertionError("writer must not be called")

    monkeypatch.setattr(task_run_worker, "_perform_step", change_after_read)
    monkeypatch.setattr(shared_profiles, "apply_shared_contact_profile", unexpected_writer)
    with history_reader_scope():
        job = await JobManager.claim_job(receipt.job_id)
        assert job is not None
        try:
            result = await _execute_claimed(job, allow_retry=False)
        except JobClaimLostError:
            assert loss == "claim"
        else:
            assert result["status"] != "done"
    assert mutation == [loss]
    assert writer_calls == []
    # Restore membership before reading protected state; grant generation remains
    # stale, and the raw synthetic row must still never have been applied.
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        async with async_session_maker.begin() as session:
            if loss == "membership":
                row = await session.scalar(
                    select(TenantUser).where(TenantUser.tenant_id == tenant, TenantUser.user_id == owner.id)
                )
                row.is_active = True
            await _pending_grants(session, tenant, [ref])
            message = await session.get(UnifiedMessage, message_id)
            assert (message.contact_id, message.connection_id) == (source, connection)


async def test_two_distinct_concurrent_adoption_jobs_do_not_upgrade_shared_workspace_lock(personal_world, monkeypatch):
    """Both jobs cross the barrier before authorization, then serialize on workspace writes."""
    import asyncio

    from app.services import task_run_worker

    require_isolated_schema()
    tenant = personal_world.tenants[0].id
    owner = personal_world.users[0]
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        target_a, _, source_a, _, ref_a = await _prepare_grant(tenant, owner)
        target_b, _, source_b, _, ref_b = await _prepare_grant(tenant, owner, "other")
        receipts = []
        for source, ref in ((source_a, ref_a), (source_b, ref_b)):
            task = await api.create_task(WorkTaskCreate(title="Distinct concurrent adoption"))
            await api.publish_plan(PlanPublication(plan=_plan(source, ref), expected_version=task.version), task.id)
            receipts.append(await api.run_task(task.id, f"concurrent-{source}"))
    assert receipts[0].job_id != receipts[1].job_id
    barrier = asyncio.Barrier(2)
    arrived = []
    actual = task_run_worker._perform_step

    async def synchronize_adoption(session, run, plan, methodology, step, outputs, search=None):
        if step.operation == "contacts.adopt_profiles":
            arrived.append(run.id)
            # Before tenant authorization; a barrier after the exclusive lock
            # would itself manufacture a deadlock.
            await asyncio.wait_for(barrier.wait(), timeout=15)
        return await actual(session, run, plan, methodology, step, outputs, search)

    monkeypatch.setattr(task_run_worker, "_perform_step", synchronize_adoption)
    with history_reader_scope():
        jobs = [await JobManager.claim_job(receipt.job_id) for receipt in receipts]
        assert all(job is not None for job in jobs)
        results = await asyncio.wait_for(
            asyncio.gather(*(_execute_claimed(job, allow_retry=False) for job in jobs)), timeout=30
        )
    assert set(arrived) == {receipt.run_id for receipt in receipts}
    assert [result["status"] for result in results] == ["done", "done"]
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        async with async_session_maker.begin() as session:
            assert await projected_shared_profiles(session, target_a) == [
                {"kind": "email", "value": "peer@example.invalid", "verified": False, "workspace_shared": True}
            ]
            assert await projected_shared_profiles(session, target_b) == [
                {"kind": "email", "value": "peerother@example.invalid", "verified": False, "workspace_shared": True}
            ]
