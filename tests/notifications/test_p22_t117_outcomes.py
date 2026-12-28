"""Personal outcomes and acknowledgements on synthetic PostgreSQL data, without provider requests."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.oauth import OAuthFlowError, WorkspaceOAuthService, encode_secret_bundle
from app.jobs.dispatcher import _notify_canonical_run
from app.models import Job, Notification, NotificationReceipt, TenantUser
from app.models.integrations.connection import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.planner import LegacyTaskId, Task, TaskPlanRevision, TaskRun
from app.services.notifications.inbox import InboxEntry, PersonalInbox
from app.services.notifications.service import notify
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.types import NotificationType
from tests.shared.fixtures.personal_workspace import personal_world

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_run_origin_actor_visibility_and_collision_with_legacy_task(personal_world, monkeypatch):
    w = personal_world
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    tenant, owner, other = w.tenants[0].id, w.users[0], w.users[1]
    now = datetime.now(timezone.utc)
    # The issued schedule ID collides with a native task, but maps to a different task.
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        task = await task_service.create(CreateTask(title="Private run", visibility="private"))
        target = await task_service.create(CreateTask(title="Mapped schedule", visibility="private"))
    task_id = task.id
    async with async_session_maker() as session, session.begin():
        session.add(LegacyTaskId(tenant_id=tenant, legacy_namespace="agent", legacy_id=task_id, task_id=target.id))
        session.add(TaskPlanRevision(tenant_id=tenant, task_id=task_id, revision=1, definition_encrypted="{}"))
        await session.flush()
        run = TaskRun(
            tenant_id=tenant,
            task_id=task_id,
            revision=1,
            manual_actor_id=owner.id,
            principal_id=owner.id,
            request_key=w.tag,
            fingerprint=w.tag,
            effective_at=now,
            status="failed",
            result={"code": "task_execution_failed", "private": "never-project"},
            admitted_inputs_encrypted="{}",
        )
        session.add(run)
        await session.flush()
        job = Job(
            tenant_id=tenant,
            task_run_id=run.id,
            initiated_by_user_id=owner.id,
            run_at=now,
            job_type="task.execute",
            status="failed",
            finished_at=now,
        )
        session.add(job)
        await session.flush()
        run.job_id = job.id
        claim = SimpleNamespace(tenant_id=tenant, initiated_by_user_id=owner.id, job_id=job.id)
        run_id = run.id

    with tenant_scope(tenant), permission_scope(owner):
        await _notify_canonical_run(claim)
        await _notify_canonical_run(claim)
    with tenant_scope(w.tenants[1].id), permission_scope(owner):
        (entry,) = await PersonalInbox(owner).entries()
        assert entry.event.related_entity_type == "canonical_task"
        assert entry.destination == f"/web/tasks/{task_id}"
        assert "never-project" not in entry.event.message
        snapshot = await PersonalInbox(owner).snapshot(w.tenants[1].id)
        (item,) = [row for row in snapshot["notifications"] if row["kind"] == "notification"]
        assert item["category"] == "errors" and item["group_key"] == entry.group_key

    # Historical run key and a stale receipt held by another workspace owner.
    async with async_session_maker() as session, session.begin():
        (await session.get(Notification, entry.event.id)).related_entity_type = "task"
    with tenant_scope(tenant), permission_scope(owner):
        await _notify_canonical_run(claim)
    async with async_session_maker() as session, session.begin():
        session.add(NotificationReceipt(user_id=other.id, notification_id=entry.event.id))
    with tenant_scope(tenant), permission_scope(owner):
        (historic,) = await PersonalInbox(owner).entries()
        assert historic.destination == entry.destination and historic.group_key == entry.group_key
        legacy = await notify.create(
            "Legacy", "safe", NotificationType.REPORT_READY, entity_type="task", entity_id=task_id
        )
        (old,) = await PersonalInbox(owner).entries(notification_id=legacy.id)
        assert old.destination == f"/web/tasks/{target.id}"
        assert old.group_key != entry.group_key
        malformed = await notify.create(
            "Broken",
            "safe",
            NotificationType.API_ERROR,
            entity_type="task",
            entity_id=task_id,
            dedup_key="task-run:not-an-id:outcome",
        )
        assert not await PersonalInbox(owner).read(malformed.id)
    with tenant_scope(tenant), permission_scope(other):
        assert not await PersonalInbox(other).entries()
        assert await PersonalInbox(other).read_window([entry.event.id]) == 0
    # A run ID from another tenant and a missing run in this tenant must
    # neither shadow the authorized result nor fall back to the mapped schedule.
    with tenant_scope(w.tenants[1].id), permission_scope(owner):
        await notify.create(
            "Wrong origin",
            "safe",
            NotificationType.API_ERROR,
            entity_type="canonical_task",
            entity_id=task_id,
            dedup_key=f"task-run:{run_id}:outcome",
        )
    with tenant_scope(tenant), permission_scope(owner):
        await notify.create(
            "Unknown run",
            "safe",
            NotificationType.API_ERROR,
            entity_type="task",
            entity_id=task_id,
            dedup_key="task-run:2147483647:outcome",
        )
        assert {e.event.id for e in await PersonalInbox(owner).entries()} == {legacy.id, entry.event.id}
    async with async_session_maker() as session, session.begin():
        (await session.get(Task, task_id)).deleted_at = now
    with tenant_scope(tenant), permission_scope(owner):
        assert not await PersonalInbox(owner).read(entry.event.id)


async def test_oauth_owned_transaction_reauth_is_private_and_once_per_incident(personal_world, monkeypatch):
    w = personal_world
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    tenant, owner, other = w.tenants[0].id, w.users[0], w.users[1]
    now = datetime.now(timezone.utc)
    service = WorkspaceOAuthService()
    secret = encode_secret_bundle(access_token="local-only", refresh_token=None, expires_at=now - timedelta(minutes=1))
    async with async_session_maker() as session, session.begin():
        row = WorkspaceConnection(
            tenant_id=tenant,
            owner_user_id=owner.id,
            label="private-label",
            platform="bitrix24",
            provider_id="bitrix24",
            auth_method="oauth2",
            schema_version=1,
            account_key=w.tag,
            config={},
            state="verified",
        )
        session.add(row)
        await session.flush()
        connection_id = row.id
        session.add(WorkspaceConnectionSecret(connection_id=connection_id, secret_encrypted=secret))

    async def refresh(actor, moment, code, session=None):
        with pytest.raises(OAuthFlowError) as exc:
            await service.refresh_tokens(
                tenant_id=tenant, actor_id=actor.id, connection_id=connection_id, now=moment, session=session
            )
        assert exc.value.code == code

    with tenant_scope(tenant), permission_scope(other):
        await refresh(other, now, "connection_denied")
    with tenant_scope(tenant), permission_scope(owner):
        async with async_session_maker() as session:
            await refresh(owner, now, "oauth_reauth_required", session)
            await session.rollback()
        assert not await PersonalInbox(owner).entries()
        await refresh(owner, now, "oauth_reauth_required")
        await refresh(owner, now + timedelta(seconds=1), "oauth_reauth_required")
        # A health probe can update the check timestamp during the same incident.
        async with async_session_maker() as session, session.begin():
            (await session.get(WorkspaceConnection, connection_id)).checked_at = now + timedelta(seconds=2)
        (entry,) = await PersonalInbox(owner).entries()
        assert entry.destination == "/web/settings?tab=connections#conn-ws-bitrix24"
        assert entry.category == "connections" and "private-label" not in entry.event.title
    async with async_session_maker() as session, session.begin():
        assert (await session.get(WorkspaceConnectionSecret, connection_id)).secret_encrypted == ""
        recipients = await session.scalars(
            select(NotificationReceipt.user_id).where(NotificationReceipt.notification_id == entry.event.id)
        )
        assert recipients.all() == [owner.id]
        session.add(NotificationReceipt(user_id=other.id, notification_id=entry.event.id))
    with tenant_scope(tenant), permission_scope(other):
        assert not await PersonalInbox(other).read(entry.event.id)
    with tenant_scope(tenant), permission_scope(owner):
        await TenantUser.objects.update_by_id(w.memberships[0].id, role_id=w.roles["viewer"].id)
        assert not await PersonalInbox(owner).read(entry.event.id)
        await TenantUser.objects.update_by_id(w.memberships[0].id, role_id=w.roles["owner"].id)
        async with async_session_maker() as session, session.begin():
            (await session.get(WorkspaceConnection, connection_id)).state = "verified"
            (await session.get(WorkspaceConnectionSecret, connection_id)).secret_encrypted = secret
        assert not await PersonalInbox(owner).entries()
        await refresh(owner, now + timedelta(minutes=5), "oauth_reauth_required")
        (renewed,) = await PersonalInbox(owner).entries()
        assert renewed.event.id != entry.event.id


async def test_read_window_only_submitted_personal_receipts_and_limit_notice(personal_world):
    w = personal_world
    owner, other = w.users[:2]
    with tenant_scope(w.tenants[0].id), permission_scope(owner):
        displayed = await notify.create(
            "Shared", "safe", NotificationType.REPORT_READY, recipient_user_ids=[owner.id, other.id]
        )
        foreign = await notify.create("Other", "safe", NotificationType.REPORT_READY, recipient_user_ids=[other.id])
        newest = await notify.rate_limit_warning("synthetic", 0)
        inbox = PersonalInbox(owner)
        (warning,) = await inbox.entries(notification_id=newest.id)
        assert warning.category == "limits" and warning.destination == "/web/settings?tab=connections"
        for ids in ([], [True], [0], [displayed.id] * 101):
            assert await inbox.read_window(ids) == 0
        assert await inbox.read_window([displayed.id, displayed.id, foreign.id]) == 1
        assert [entry.event.id for entry in await inbox.entries(is_read=False)] == [newest.id]
    with tenant_scope(w.tenants[0].id), permission_scope(other):
        assert {e.event.id for e in await PersonalInbox(other).entries(is_read=False)} == {displayed.id, foreign.id}


@pytest.mark.parametrize(
    "entity, severity, category",
    [
        ("canonical_task", "warning", "results"),
        ("canonical_task", "action_required", "errors"),
        ("planner_reminder", "warning", "reminders"),
        ("commitment_reminder", "info", "reminders"),
        ("document_approval", "action_required", "approvals"),
        ("document_approval", "info", "results"),
        ("action", "action_required", "approvals"),
        ("social_morning_brief_v2", "info", "digests"),
    ],
)
async def test_notification_categories(entity, severity, category):
    event = Notification(
        related_entity_type=entity, severity=severity, notification_type=NotificationType.SYSTEM_UPDATE
    )
    assert InboxEntry(None, event, "/").category == category
