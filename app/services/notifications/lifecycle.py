"""Transactional replay protection, incident grouping and personal expiry policy."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from json import dumps

from sqlalchemy import Integer, and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import array, insert

from app.models import Notification as Event
from app.models import NotificationReceipt as Receipt
from app.models.integrations.connection import WorkspaceConnection
from app.models.notifications.delivery import NotificationDelivery
from app.models.notifications.notification import QUOTA_ENTITIES, NotificationReplay, outcome_run_id
from app.types import NotificationType as Kind

SOURCE_KEYS = ("source-auth-required:", "source-credential-unavailable:")


def active_delivery(*conditions):
    return (
        select(NotificationDelivery.id)
        .where(
            NotificationDelivery.notification_id == Event.id,
            NotificationDelivery.state.in_(("pending", "sending", "unknown")),
            *conditions,
        )
        .exists()
    )


def _digest(values, owners):
    entity = values["related_entity_type"]
    if entity == "task" and outcome_run_id(values["dedup_key"]):
        entity = "canonical_task"
    fields = (
        values["title"],
        values["message"],
        values["notification_type"].name,
        entity,
        values["related_entity_id"],
        values["severity"],
        sorted(owners),
    )
    return sha256(dumps(fields).encode()).hexdigest()


def _marker(event, values, owners):
    # Static source keys identify an open incident and may recur after recovery.
    key = values["dedup_key"]
    if not key or (values["notification_type"] == Kind.SOURCE_AUTH_REQUIRED and key.startswith(SOURCE_KEYS)):
        return
    return dict(tenant_id=event.tenant_id, dedup_key=key, fingerprint=_digest(values, owners), event_id=event.id)


async def remember(session, event, values, owners):
    if marker := _marker(event, values, owners):
        await session.execute(insert(NotificationReplay).values(**marker).on_conflict_do_nothing())


async def preserve_history(session, events):
    """Cover pre-migration rows before their first receipt disappears."""
    keyed = {event.id: event for event in events if event.dedup_key}
    if not keyed:
        return
    owners = {key: [] for key in keyed}
    for event_id, user_id in await session.execute(
        select(Receipt.notification_id, Receipt.user_id).where(Receipt.notification_id.in_(keyed))
    ):
        owners[event_id].append(user_id)
    markers = [marker for event in keyed.values() if (marker := _marker(event, vars(event), owners[event.id]))]
    if markers:
        await session.execute(insert(NotificationReplay).values(markers).on_conflict_do_nothing())


async def _existing(session, values, owners):
    key = values["dedup_key"]
    origin = values["tenant_id"]
    # Lock the live row before checking its marker: a concurrent sweep may
    # have removed either the row or some of its original recipients.
    event = await session.scalar(
        select(Event).where(Event.tenant_id == origin, Event.dedup_key == key).with_for_update()
    )
    marker = await session.get(NotificationReplay, (origin, key))
    if marker:
        if marker.fingerprint != _digest(values, owners):
            raise ValueError("Notification dedup key reused for different content or recipients")
        if event is None:
            event = await session.scalar(select(Event).where(Event.tenant_id == origin, Event.id == marker.event_id))
        return True, event
    if event is not None:
        current = set(await session.scalars(select(Receipt.user_id).where(Receipt.notification_id == event.id)))
        if _digest(vars(event), current) != _digest(values, owners):
            raise ValueError("Notification dedup key reused for different content or recipients")
        return True, event
    return False, None


async def resolve_errors(session, tenant_id, entity, entity_id, *, through=None):
    """A healthy result resolves the resource problem in its origin only."""
    if entity_id is None:
        return
    conditions = []
    if through:
        # A delayed background success must not close a newer failure.
        prefix, _, number = through.partition(":")
        sequence = number.partition(":")[0]
        if sequence.isdecimal() and prefix in ("job-outcome", "task-run"):
            conditions.append(
                or_(
                    Event.dedup_key.is_(None),
                    func.substring(Event.dedup_key, f"^{prefix}:([0-9]+):").cast(Integer) <= int(sequence),
                )
            )
    await session.execute(
        update(Event)
        .where(
            *conditions,
            Event.tenant_id == tenant_id,
            Event.related_entity_type == entity,
            Event.related_entity_id == entity_id,
            Event.notification_type == Kind.API_ERROR,
            Event.resolved_at.is_(None),
        )
        .values(resolved_at=func.now())
    )


async def publish_event(session, values, owners, *, recovered=False, fresh_only=False):
    key = values["dedup_key"]
    origin = values["tenant_id"]
    entity, entity_id = values["related_entity_type"], values["related_entity_id"]
    incident = (
        values["notification_type"] == Kind.API_ERROR
        and entity_id is not None
        and entity in ("source", "task", "canonical_task")
    )
    if key or incident or recovered:
        # Serialize the missing-row case, including concurrent different attempts.
        await session.execute(select(func.pg_advisory_xact_lock(22173, origin)))
    if key:
        duplicate, event = await _existing(session, values, owners)
        if duplicate:
            return None if fresh_only else event
    if entity == "workspace_connection" and values["notification_type"] == Kind.SOURCE_AUTH_REQUIRED:
        # A distinct post-renewal incident supersedes all earlier events, even
        # if the new receipt is dismissed before the next sweep.
        await session.execute(
            update(Event)
            .where(
                Event.tenant_id == origin,
                Event.related_entity_type == entity,
                Event.related_entity_id == entity_id,
                Event.notification_type == Kind.SOURCE_AUTH_REQUIRED,
                Event.resolved_at.is_(None),
            )
            .values(resolved_at=func.now())
        )
    if recovered:
        await resolve_errors(session, origin, entity, entity_id, through=key)
        if not owners:
            return None
    if incident:
        same_owners = (
            select(func.array_agg(Receipt.user_id))
            .where(Receipt.notification_id == Event.id)
            .correlate(Event)
            .scalar_subquery()
        )
        # Compare sets in SQL, including the archive-only case.

        event = await session.scalar(
            select(Event)
            .where(
                Event.tenant_id == origin,
                Event.related_entity_type == entity,
                Event.related_entity_id == entity_id,
                Event.notification_type == Kind.API_ERROR,
                Event.severity == values["severity"],
                Event.resolved_at.is_(None),
                ~active_delivery(),
                Event.title == values["title"],
                or_(
                    Event.message == values["message"],
                    Event.message == func.concat(values["message"], " · Повторений: ", Event.occurrences),
                ),
                Event.created_at > datetime.now(timezone.utc) - timedelta(days=7),
                or_(Event.expires_at.is_(None), Event.expires_at > func.now()),
                (
                    and_(
                        same_owners.bool_op("@>")(array(list(owners), type_=Integer)),
                        same_owners.bool_op("<@")(array(list(owners), type_=Integer)),
                    )
                    if owners
                    else same_owners.is_(None)
                ),
                Event.dedup_key.startswith("task-run:") if entity == "canonical_task" else True,
            )
            .order_by(Event.id.desc())
            .limit(1)
            .with_for_update()
        )
        if event is not None:
            await preserve_history(session, [event])
            event.occurrences += 1
            event.dedup_key = key
            event.title = values["title"]
            event.message = f"{values['message']} · Повторений: {event.occurrences}"
            event.created_at = datetime.now(timezone.utc)
            event.expires_at = values["expires_at"]
            await session.execute(
                update(Receipt)
                .where(
                    Receipt.notification_id == event.id,
                    Receipt.dismissed_at.is_(None),
                )
                .values(read_at=None)
            )
            await remember(session, event, values, owners)
            return None if fresh_only else event
    event = (await session.execute(insert(Event).values(**values).returning(Event))).scalar_one()
    if owners:
        await session.execute(insert(Receipt).values([dict(notification_id=event.id, user_id=uid) for uid in owners]))
    await remember(session, event, values, owners)
    return event


async def source_recovered(source):
    """Only published collection results can clear a source or personal access problem."""
    from app.core.database import async_session_maker
    from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
    from app.services.social.source_access import resolve_access

    origin = getattr(source, "tenant_id", None)
    if not origin or (not is_bypass() and current_tenant_id() != origin):
        return
    with tenant_scope(origin):
        async with async_session_maker() as session, session.begin():
            await resolve_errors(session, origin, "source", source.id)
            pending = (
                Event.tenant_id == origin,
                Event.related_entity_type == "connection",
                Event.notification_type == Kind.SOURCE_AUTH_REQUIRED,
                Event.resolved_at.is_(None),
            )
            if not await session.scalar(select(Event.id).where(*pending).limit(1)):
                return
            access = (await resolve_access([source])).get(source.id)
            if not access or not access.owner_user_id or not access.status or access.status.state != "connected":
                return
            owner = access.owner_user_id
            await session.execute(
                update(Event)
                .where(
                    *pending,
                    or_(
                        Event.dedup_key == f"source-auth-required:{access.platform}:{owner}",
                        Event.dedup_key.startswith(
                            f"source-credential-unavailable:{access.platform}:{owner}:", autoescape=True
                        ),
                    ),
                    select(Receipt.id).where(Receipt.notification_id == Event.id, Receipt.user_id == owner).exists(),
                )
                .values(resolved_at=func.now(), dedup_key=None)
            )


def expired(now):
    """SQL predicate shared by read-only projections and the physical sweep."""
    oauth_active = (
        select(WorkspaceConnection.id)
        .where(
            WorkspaceConnection.tenant_id == Event.tenant_id,
            WorkspaceConnection.id == Event.related_entity_id,
            WorkspaceConnection.is_active.is_(True),
            WorkspaceConnection.state == "reauth",
        )
        .exists()
    )
    success = and_(
        Event.notification_type == Kind.REPORT_READY,
        Event.severity == "info",
        or_(Event.dedup_key.startswith("job-outcome:"), Event.dedup_key.startswith("task-run:")),
    )
    reconnect = Event.notification_type == Kind.SOURCE_AUTH_REQUIRED
    quota = Event.related_entity_type.in_(QUOTA_ENTITIES)
    return or_(
        Event.resolved_at.is_not(None),
        case(
            (and_(reconnect, Event.related_entity_type == "workspace_connection"), ~oauth_active),
            (reconnect, False),
            (and_(quota, Event.expires_at.is_not(None)), Event.expires_at <= now),
            else_=or_(
                Event.expires_at <= now,
                Event.created_at <= now - timedelta(days=7),
                and_(success, Event.created_at <= now - timedelta(days=3)),
            ),
        ),
    )


def receipt_due(now):
    return or_(
        Receipt.dismissed_at.is_not(None),
        expired(now),
        and_(Event.notification_type != Kind.SOURCE_AUTH_REQUIRED, Receipt.read_at <= now - timedelta(hours=24)),
    )
