"""Owner-local PG lane: real command rows and connection checks, in-memory upstream only."""

import pytest
from sqlalchemy import select, update

from app.core.database import async_session_maker
from app.core.permissions import get_current_user, has_permission
from app.core.tenant_context import current_tenant_id
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.catalog.task_capabilities import Direction, ResourceKind
from app.integrations.external_tasks.bitrix24 import Bitrix24FixtureAdapter
from app.integrations.external_tasks.contract import ExternalTaskRef, ProviderUnavailable, TransitionOutcome
from app.integrations.external_tasks.transitions import TRANSITION_CAPABILITY
from app.integrations.task_resource_pins import WorkspaceConnectionPin
from app.integrations.task_resources import ResolutionIssue, ResourceSelection, resolve_task_resource
from app.models import ActionAuditEvent, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.actions.business_command import BusinessCommand
from app.services.commands import ledger
from app.services.commands.registry import get_capability
from app.types import ActionType
from app.utils.crypto import encrypt_secret
from tests.p11_t12_audit_cleanup import purge_tenant_audit_events
from tests.shared.crm_transition import FixtureFlow, Scope

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def crm_workspace(workspace):
    tenant = workspace.tenants[0].id
    try:
        yield workspace
    finally:
        await purge_tenant_audit_events(tenant)
        with workspace.scope():
            async with async_session_maker() as session:
                assert (
                    await session.scalar(
                        select(ActionAuditEvent.id).where(ActionAuditEvent.tenant_id == tenant).limit(1)
                    )
                    is None
                )


async def seed(tenant, owner):
    async with async_session_maker() as session, session.begin():
        row = WorkspaceConnection(
            tenant_id=tenant,
            owner_user_id=owner,
            platform="bitrix24",
            provider_id="bitrix24",
            auth_method="oauth_token",
            schema_version=CATALOG_VERSION,
            label="Fixture only",
            account_key="fixture.invalid",
            config={"domain": "fixture.invalid", "write_consent": True},
            state="verified",
            is_active=True,
        )
        session.add(row)
        await session.flush()
        session.add(
            WorkspaceConnectionSecret(
                connection_id=row.id, secret_encrypted=encrypt_secret('{"access_token":"synthetic"}')
            )
        )
        return ResourceSelection(ResourceKind.CRM, row.id, credential_pin=WorkspaceConnectionPin.from_connection(row))


async def make_flow(workspace, outcome):
    tenant = workspace.tenants[0].id
    owner = workspace.user.id
    selection = await seed(tenant, owner)

    async def resolve():
        if (
            current_tenant_id() != tenant
            or get_current_user().id != owner
            or not has_permission(get_current_user(), "source", ActionType.VIEW)
        ):
            return None
        async with async_session_maker() as session:
            result = await resolve_task_resource(
                session,
                tenant_id=tenant,
                actor_id=owner,
                capability_id="bitrix24.external_tasks.get",
                direction=Direction.READ,
                selection=selection,
            )
            if isinstance(result, ResolutionIssue):
                return None
            row = await session.get(WorkspaceConnection, selection.resource_id)
            return Scope(tenant, row.id, owner, consent=row.config.get("write_consent") is True, enabled=True)

    adapter = Bitrix24FixtureAdapter(tenant, selection.resource_id, owner, outcome=outcome)
    return FixtureFlow(adapter, ledger.command_ledger, resolve), ExternalTaskRef(selection.resource_id, "7")


@pytest.mark.parametrize("outcome", list(TransitionOutcome))
async def test_real_ledger_fixture_outcomes(crm_workspace, monkeypatch, outcome):
    w = crm_workspace
    spec = get_capability(TRANSITION_CAPABILITY)
    assert not spec.enabled_by_default and spec.kill_switch_key == "KILL_EXTERNAL_TASK_TRANSITION"
    monkeypatch.setattr(ledger, "RUNTIME_ENABLED_CAPABILITIES", {TRANSITION_CAPABILITY})
    with w.scope():
        f, ref = await make_flow(w, outcome)
        summary = await f.visible(ref)
        preview = await f.preview(ref, "close", summary.conflict_token)
        assert preview["state"] == "previewed" and not f.adapter.attempts
        approval = await f.approve(preview["payload_hash"])
        assert approval["approved_user_id"] == w.user.id
        if outcome in (TransitionOutcome.UNKNOWN, TransitionOutcome.PENDING):
            with pytest.raises(ledger.CommandTimeoutUnknown):
                await f.execute()
            row = await f.ledger.get_command(preview["id"])
            assert row["state"] == "unknown"
            if outcome is TransitionOutcome.UNKNOWN:
                reads = f.adapter.reads
                row = await f.reconcile()
                assert row["state"] == "succeeded" and f.adapter.reads == reads + 1
        else:
            row = await f.execute()
            assert row["state"] == ("succeeded" if outcome is TransitionOutcome.SUCCEEDED else "failed")
        assert len(f.adapter.attempts) == 1 and f.adapter.attempts[0].outcome is outcome
        persisted = await f.ledger.get_command(preview["id"])
        assert persisted["state"] == row["state"] == persisted["targets"][0]["state"]
        assert persisted["target_refs"] == [ref.key]
        async with async_session_maker() as session:
            command = await session.get(BusinessCommand, preview["id"])
            assert (command.tenant_id, command.connection_id) == (w.tenants[0].id, ref.connection_id)
            assert command.payload["evidence"] == "fixture"
            assert summary.title not in repr((command.payload, command.preview_snapshot, command.outcome_summary))


@pytest.mark.parametrize("revoked", [True, False])
async def test_revocation_or_kill_after_approval(crm_workspace, monkeypatch, revoked):
    w = crm_workspace
    monkeypatch.setattr(ledger, "RUNTIME_ENABLED_CAPABILITIES", {TRANSITION_CAPABILITY})
    with w.scope():
        f, ref = await make_flow(w, TransitionOutcome.SUCCEEDED)
        row = await f.preview(ref, "close", "v1")
        await f.approve(row["payload_hash"])
        if revoked:
            async with async_session_maker() as session, session.begin():
                await session.execute(
                    update(WorkspaceConnection)
                    .where(
                        WorkspaceConnection.tenant_id == w.tenants[0].id, WorkspaceConnection.id == ref.connection_id
                    )
                    .values(is_active=False)
                )
            assert await f.visible(ref) is None
            with pytest.raises(ProviderUnavailable):
                await f.execute()
        else:
            monkeypatch.setattr(ledger, "RUNTIME_KILL_SWITCHES", {"KILL_EXTERNAL_TASK_TRANSITION": True})
            with pytest.raises(ledger.CommandDenied):
                await f.execute()
        assert not f.adapter.attempts
    with w.scope(index=1):
        assert await f.visible(ref) is None
