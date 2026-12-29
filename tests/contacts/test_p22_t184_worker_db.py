"""Local PG: real canonical task worker consumes an explicit synthetic share grant.

No provider reader is installed; persisted direct-mail history is the only input.
The fixture's owner controls the workspace and positive grant.
"""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from app.api.v2 import tasks as api
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION
from app.jobs.dispatcher import _execute_claimed
from app.models import UnifiedMessage, WorkspaceConnection, WorkspaceConnectionSecret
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


async def _prepare_grant(tenant, owner):
    mailbox = "owner@example.invalid"
    peer = "peer@example.invalid"
    target = await create_manual_contact(workspace_id=tenant, name="Chosen")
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
    return {
        "steps": [
            {
                "name": "read",
                "operation": "messages.read_connected",
                "account_scope": "selected",
                "connection_ids": [connection],
            },
            {
                "name": "adopt",
                "operation": "contacts.adopt_profiles",
                "inputs": {"messages": ["read"]},
                "parameters": {"grant_refs": [ref]},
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
