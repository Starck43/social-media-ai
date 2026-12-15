"""Synthetic queue inputs for private scheduler drills."""

from datetime import timedelta

from app.core.database import async_session_maker
from app.models import (
    Contact,
    DocumentApproval,
    DocumentRevision,
    KnowledgeDocument,
    Notification,
    NotificationDelivery,
    NotificationReceipt,
)
from app.models.communications.outbox import OutboxMessage, OutboxTarget
from app.models.planner import PlannerReminder, PlannerTask, Task
from app.types import NotificationType


async def approval(db, tenant, user, due):
    digest = "sha256:" + "d" * 64
    doc = KnowledgeDocument(
        tenant_id=tenant,
        title="Test",
        source_ref="test",
        data_boundary="cloud",
        acl_scope="collection.source.view",
        owner_user_id=user,
    )
    db.add(doc)
    await db.flush()
    revision = DocumentRevision(
        tenant_id=tenant,
        document_id=doc.id,
        version=1,
        content_hash=digest,
        body_text="Test",
        status="draft",
        author="test",
        author_user_id=user,
    )
    db.add(revision)
    await db.flush()
    doc.current_revision_id = revision.id
    row = DocumentApproval(
        tenant_id=tenant,
        document_id=doc.id,
        revision_id=revision.id,
        revision_hash=digest,
        requester_user_id=user,
        approver_user_id=user,
        status="pending",
        request_idempotency_key="test",
        request_hash=digest,
        requested_at=due - timedelta(hours=1),
        expires_at=due,
    )
    db.add(row)
    await db.flush()
    return row


async def reminder(db, tenant, user, due, kind):
    attrs = dict(
        tenant_id=tenant,
        owner_user_id=user,
        title_encrypted="Test",
        timezone="UTC",
        priority="medium",
        occurrence_key="once",
        series_template_encrypted="{}",
    )
    if kind == "reminder":
        task = PlannerTask(**attrs)
        db.add(task)
        await db.flush()
        db.add(
            PlannerReminder(
                tenant_id=tenant,
                task_id=task.id,
                recipient_user_id=user,
                preset="custom",
                remind_at=due,
                next_attempt_at=due,
                state="deferred",
            )
        )
        return
    task = Task(**attrs, visibility="private")
    db.add(task)
    await db.flush()
    event = Notification(
        tenant_id=tenant,
        title="Test",
        message="Test",
        notification_type=NotificationType.SYSTEM_UPDATE,
        dedup_key="test:attempt:1",
        related_entity_type="commitment_reminder",
        related_entity_id=task.id,
    )
    db.add(event)
    await db.flush()
    db.add(NotificationReceipt(notification_id=event.id, user_id=user))
    await db.flush()
    db.add(
        NotificationDelivery(
            tenant_id=tenant,
            notification_id=event.id,
            user_id=user,
            channel="email",
            state=kind,
            next_attempt_at=due,
            sent_at=due - timedelta(hours=24) if kind == "sent" else None,
        )
    )


async def outbox(db, tenant, user, due, connection, *, stale=False):
    contact = Contact(tenant_id=tenant, display_name_encrypted="Test")
    db.add(contact)
    await db.flush()
    state = "claimed" if stale else "approved"
    message = OutboxMessage(
        tenant_id=tenant,
        author_id=user,
        contact_id=contact.id,
        idempotency_key="test",
        request_hash="test",
        content_encrypted="Test",
        content_hash="test",
        purpose="transactional",
        timezone="UTC",
        scheduled_at=due,
        state=state,
        approved_by=user,
        approved_hash="test",
        approval_expires_at=due + timedelta(hours=1),
    )
    db.add(message)
    await db.flush()
    db.add(
        OutboxTarget(
            tenant_id=tenant,
            message_id=message.id,
            channel="email",
            connection_id=connection,
            identity_id=1,
            recipient_encrypted="test@example.invalid",
            credential_hash="test",
            content_hash="test",
            idempotency_key="test",
            state=state,
            dispatch_after=due,
            attempts=int(stale),
            claim_token="test" if stale else None,
            claimed_at=due - timedelta(minutes=5) if stale else None,
        )
    )


async def seed_minute_queue(workspace, name, due):
    tenant, user = workspace.tenants[0].id, workspace.user.id
    async with async_session_maker() as db, db.begin():
        if name == "document-approvals-expire":
            await approval(db, tenant, user, due)
        elif name == "planner-reminders-dispatch":
            await reminder(db, tenant, user, due, "reminder")
        elif name == "comms-outbox-dispatch":
            from tests.jobs.test_p22_t03_execution_plan_db import _connection

            connection, _ = await _connection(workspace)
            await outbox(db, tenant, user, due, connection)
