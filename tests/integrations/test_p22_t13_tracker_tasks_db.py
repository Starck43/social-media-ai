"""Local-only PostgreSQL handoff: real scoped grants, command ledger and canonical links."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.database import async_session_maker
from app.integrations.catalog import CATALOG_VERSION, JIRA_CLOUD, SLACK
from app.integrations.external_tasks.slack import SlackContext
from app.integrations.external_tasks.transitions import TRANSITION_CAPABILITY
from app.integrations.oauth.service import encode_secret_bundle
from app.models import (
    ActionAuditEvent,
    SourceObject,
    Task,
    TaskSourceLink,
    WorkspaceConnection,
    WorkspaceConnectionSecret,
)
from app.services.commands import ledger
from app.services.workspace.tracker_tasks import (
    WorkspaceGateway,
    installations,
    jira_window,
    linked_messages,
    save_context,
)
from tests.p11_t12_audit_cleanup import purge_tenant_audit_events
from tests.shared.tracker_http import HTTP, JIRA, LINK
from tests.shared.tracker_http import SLACK as SLACK_GRANT

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def seed(workspace, profile, grant):
    i = grant.installation
    async with async_session_maker() as session, session.begin():
        row = WorkspaceConnection(
            tenant_id=workspace.tenants[0].id,
            owner_user_id=workspace.user.id,
            platform=profile.platform,
            provider_id=profile.id,
            auth_method=profile.auth_type,
            schema_version=CATALOG_VERSION,
            label="Same display name",
            account_key=f"{i.namespace}:{i.subject}",
            config=dict(
                namespace=i.namespace,
                subject=i.subject,
                hostname=i.hostname,
                resources=sorted(grant.resources),
                write_consent=grant.consent,
            ),
            is_active=True,
            state="verified",
        )
        session.add(row)
        await session.flush()
        session.add(
            WorkspaceConnectionSecret(
                connection_id=row.id,
                secret_encrypted=encode_secret_bundle(
                    access_token="synthetic-" + profile.id,
                    refresh_token=None,
                    expires_at=datetime.now(timezone.utc) + timedelta(days=1),
                    scope=" ".join(sorted(grant.scopes)),
                ),
            )
        )
        return row.id


class Transport(HTTP):
    def transition_released(self, installation):
        return installation.provider == JIRA_CLOUD.id

    async def request(self, i, method, url, *, token, **kwargs):
        assert token == "synthetic-" + i.provider
        return await super().request(i, method, url, **kwargs)


@pytest.fixture
async def tracker_workspace(workspace):
    """Finalize before the shared fixture removes its tenants, including on assertion failure."""
    tenant_id = workspace.tenants[0].id  # Only the first fresh workspace admits tracker commands.
    try:
        yield workspace
    finally:
        await purge_tenant_audit_events(tenant_id)
        with workspace.scope():
            async with async_session_maker() as session:
                remaining = await session.scalar(
                    select(ActionAuditEvent.id).where(ActionAuditEvent.tenant_id == tenant_id).limit(1)
                )
                assert remaining is None, "Tracker audit evidence survived fixture cleanup"


async def test_real_ledger_and_private_task_with_reference_only(tracker_workspace, monkeypatch):
    workspace = tracker_workspace
    monkeypatch.setattr(ledger, "RUNTIME_ENABLED_CAPABILITIES", {TRANSITION_CAPABILITY})
    transport = Transport()
    gateway = WorkspaceGateway(transport)
    with workspace.scope():
        jira_id = await seed(workspace, JIRA_CLOUD, JIRA)
        slack_id = await seed(workspace, SLACK, SLACK_GRANT)
        installed = await installations(transport)
        window = await jira_window(gateway, installed, jira_id)
        page = await window.adapter.list_tasks(jira_id)
        ref = page.items[0].ref
        detail, options = await window.open(ref)
        preview = await window.preview(ref, options[0].code, detail.conflict_token)
        assert not transport.posts
        assert (await window.submit(ref, preview["id"], preview["hash"])).status == "Done"
        assert len(transport.posts) == 1

        slack = SlackContext(gateway, installed[slack_id])
        for _ in range(2):
            message = await slack.resolve(LINK)
            task_id = await save_context(gateway, slack, message, title="Personal follow-up")
            await window.open(ref)
            await save_context(gateway, slack, message, issue=(installed[jira_id], ref))
        assert await linked_messages(gateway, installed, ref) == [message]
        async with async_session_maker() as session:
            task = await session.get(Task, task_id)
            assert task.title_encrypted == "Personal follow-up" and task.visibility == "private"
            keys = set(
                await session.scalars(select(SourceObject.external_id).where(SourceObject.connection_id == slack_id))
            )
            assert keys == {message.ref.key, f"jira-link:{ref.key}:{message.ref.key}"}
            assert list(
                await session.scalars(
                    select(TaskSourceLink.task_id)
                    .join(SourceObject, SourceObject.id == TaskSourceLink.source_object_id)
                    .where(SourceObject.connection_id == slack_id)
                )
            ) == [task_id]
        transport.channel["is_member"] = False
        assert await linked_messages(gateway, installed, ref) == [None]
        assert len(transport.posts) == 1

    with workspace.scope(index=1):
        assert await installations(transport) == {}
