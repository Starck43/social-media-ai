"""Real PostgreSQL plans on skewed queues, never on a standing database."""

from datetime import timedelta
from importlib import import_module

import pytest
from sqlalchemy import String, cast, func, insert, literal, select, text, true

from app.core.database import async_session_maker
from app.models import (
    DocumentApproval,
    DocumentRevision,
    KnowledgeDocument,
    Notification,
    NotificationDelivery,
    NotificationReceipt,
)
from app.models.communications.outbox import OutboxTarget
from app.models.planner import PlannerReminder, PlannerTask
from app.tasks.maintenance_due import due_probe
from scripts.rehearse_task_fence import _check_target
from tests.jobs.test_p22_t03_execution_plan_db import _connection
from tests.jobs.test_p22_t12_system_schedules import NOW
from tests.jobs.test_p22_t97_due_plan import _plans
from tests.shared.maintenance_queues import approval, outbox, reminder

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
SIZE = 4096


async def _expand(db, tenant, model, **changes):
    """Copy one synthetic row using negative keys for matching child FKs."""
    table = model.__table__
    columns = [c for c in table.c if c.name != "id" or "id" in changes]
    source = select(table).limit(1)
    if "tenant_id" in table.c:
        source = source.where(table.c.tenant_id == tenant)
    else:
        assert model is NotificationReceipt
        source = source.where(
            table.c.notification_id.in_(
                select(Notification.id).where(Notification.tenant_id == tenant, Notification.id > 0)
            )
        )
    seed = source.subquery()
    series = func.generate_series(1, SIZE).table_valued("i").render_derived()
    projection = [changes[c.name](series.c.i) if c.name in changes else seed.c[c.name] for c in columns]
    statement = select(*projection).select_from(seed.join(series, true()))
    result = await db.execute(insert(table).from_select(columns, statement))
    assert result.rowcount == SIZE


async def _load(db, tenant, user, connection):
    future = NOW + timedelta(minutes=1)
    await approval(db, tenant, user, future)
    await outbox(db, tenant, user, future, connection)
    await reminder(db, tenant, user, future, "reminder")
    await reminder(db, tenant, user, future, "sent")
    await db.flush()

    def key(i):
        return -i

    def label(i):
        return cast(i, String)

    await _expand(db, tenant, KnowledgeDocument, id=key, current_revision_id=key)
    await _expand(db, tenant, DocumentRevision, id=key, document_id=key)
    await _expand(db, tenant, DocumentApproval, document_id=key, revision_id=key, request_idempotency_key=label)
    await _expand(db, tenant, OutboxTarget, identity_id=key, idempotency_key=label)
    await _expand(db, tenant, PlannerTask, id=key, occurrence_key=label)
    await _expand(db, tenant, PlannerReminder, task_id=key)
    # Old deliveries unrelated to commitments must not trigger escalation.
    await _expand(db, tenant, Notification, id=key, dedup_key=label, related_entity_type=lambda i: literal("other"))
    await _expand(db, tenant, NotificationReceipt, notification_id=key)
    await _expand(
        db, tenant, NotificationDelivery, notification_id=key, sent_at=lambda i: literal(NOW - timedelta(days=7))
    )
    await db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    for model in (DocumentApproval, OutboxTarget, PlannerReminder, Notification, NotificationDelivery):
        await db.execute(text(f"ANALYZE t12_drill.{model.__tablename__}"))


async def test_skewed_queue_probes(drill, workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        connection, _ = await _connection(workspace)
        async with async_session_maker() as db:
            await _check_target(db)
            assert await db.scalar(text("SELECT pg_try_advisory_xact_lock(1370093)"))
            await _load(db, tenant, workspace.user.id, connection)
            scans = {}
            for kind in ("comms.outbox.dispatch", "documents.approvals.expire", "planner.reminders.dispatch"):
                for offset in (0, 1):
                    query = due_probe(kind, tenant, NOW + timedelta(minutes=offset))
                    assert await db.scalar(query) is bool(offset)
                    scans[kind, offset] = await _plans(db, f"{kind}-{offset}", query)
            await db.rollback()
            # An idle check must not walk the entire tenant queue under either plan.
            assert all(max(counts) < SIZE for (_, offset), counts in scans.items() if offset == 0), scans


async def test_queue_index_roundtrip(drill):
    """Dropping and restoring the migration indexes must reproduce the ORM definitions."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = import_module("tests.fixtures.historical.versions.0177_p22t97_queue_indexes")

    def cycle(connection):
        def indexes():
            return dict(
                connection.execute(
                    text("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 't12_drill'")
                ).all()
            )

        before = indexes()
        names = {name for name, *_ in migration.INDEXES}
        assert names <= before.keys()
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert indexes() == {name: sql for name, sql in before.items() if name not in names}
            migration.upgrade()
            assert indexes() == before

    async with async_session_maker() as db:
        await _check_target(db)
        assert await db.scalar(text("SELECT pg_try_advisory_xact_lock(1370093)"))
        await (await db.connection()).run_sync(cycle)
        await db.rollback()
