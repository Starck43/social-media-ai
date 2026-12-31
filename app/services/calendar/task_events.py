"""One explicitly confirmed event for a local task. No planner-task identity or schedule changes."""

from contextlib import asynccontextmanager
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from itsdangerous import BadData, URLSafeTimedSerializer
from pydantic import Field, StrictInt
from sqlalchemy import select

from app.core.config import settings
from app.core.database import with_db_session
from app.integrations.calendar.yandex_api import YandexEventCreator
from app.integrations.oauth.service import OAuthFlowError, decode_secret_bundle
from app.models import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.calendar import CalendarEvent
from app.models.planner import TaskPlanRevision, TaskSourceLink
from app.schemas.business import BusinessSchema
from app.services.calendar.contracts import CalendarError, EventInput, ReauthRequired
from app.services.calendar.service import CAPABILITY, calendar_service, digest
from app.services.commands.ledger import CommandDenied, CommandError, _is_capability_enabled, _verify_member_grant
from app.services.commands.registry import get_capability
from app.services.connections.visibility import hidden_providers
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.types import ActionType

PROVIDER_LABELS = {"google_calendar": "Google Календарь", "yandex_calendar": "Яндекс Календарь"}
RELATION = "calendar_event"


class TaskEvent(BusinessSchema):
    task_id: StrictInt = Field(gt=0)
    expected_version: StrictInt = Field(gt=0)
    connection_id: StrictInt = Field(gt=0)
    start: str = Field(max_length=16)
    end: str = Field(max_length=16)
    timezone: str = Field(min_length=1, max_length=100)

    def event(self, title):
        try:
            zone = ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("invalid_timezone") from None

        def instant(value):
            local = datetime.strptime(value, "%Y-%m-%dT%H:%M").replace(tzinfo=zone)
            # Both a missing wall time and a repeated one require another explicit choice.
            if local.utcoffset() != local.replace(fold=1).utcoffset():
                raise ValueError("ambiguous_event_time")
            return local

        return EventInput(title=title, start=instant(self.start), end=instant(self.end), timezone=self.timezone)


def _serializer():
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt="canonical-task-calendar-v1")


def continuation(tenant, actor, task_id, version):
    return _serializer().dumps([tenant, actor, task_id, version])


def _verify(token, expected, ttl):
    try:
        if _serializer().loads(token, max_age=ttl) == expected:
            return
    except (BadData, TypeError, AttributeError):
        pass
    raise PlannerConflict("calendar_stale_preview")


async def _task(session, identity, task_id, version):
    if not task_service.action_allowed(identity, ActionType.UPDATE):
        raise PermissionError("task_update_denied")
    task = await task_service._task(session, task_id, identity, lock=True)
    if task.version != version:
        raise PlannerConflict("calendar_stale_task")
    task_service._editable(task, version)
    if task.recurrence:
        raise PlannerConflict("calendar_manual_task_required")
    plan = await session.scalar(
        select(TaskPlanRevision.revision)
        .where(TaskPlanRevision.tenant_id == identity[0], TaskPlanRevision.task_id == task_id)
        .limit(1)
    )
    if plan is not None:
        raise PlannerConflict("calendar_manual_task_required")
    return task


async def _linked(session, tenant, task_id):
    return await session.scalar(
        select(CalendarEvent.state)
        .join(TaskSourceLink, TaskSourceLink.source_object_id == CalendarEvent.source_object_id)
        .where(
            TaskSourceLink.tenant_id == tenant,
            TaskSourceLink.task_id == task_id,
            TaskSourceLink.relation == RELATION,
            CalendarEvent.tenant_id == tenant,
        )
        .limit(1)
    )


def _destination(conn):
    calendar = conn.config["calendar_id"]
    if conn.config.get("calendar_api") == "rest":
        calendar = f"{conn.label} · {calendar}"
    return f"{PROVIDER_LABELS[conn.provider_id]} · {calendar} · #{conn.id}"


async def _rest_grant(session, conn, task, identity, *, lock=False):
    """Bind a preview to the owner's current grant without refreshing or dispatching."""
    from app.services.connections.provider_oauth import ProviderOAuthError, validate_yandex_calendar_grant

    if task.owner_user_id != identity[1]:
        raise PermissionError("calendar_owner_required")
    secret = await session.get(WorkspaceConnectionSecret, conn.id, with_for_update=lock)
    if secret is None:
        raise ReauthRequired()
    try:
        bundle = decode_secret_bundle(secret.secret_encrypted)
        validate_yandex_calendar_grant(conn, bundle)
    except (ProviderOAuthError, OAuthFlowError):
        raise ReauthRequired() from None
    return digest(secret.secret_encrypted)


async def _prepare_create(session, conn, event):
    from app.services.connections.provider_oauth import ProviderOAuthError, resolve_oauth_access_token

    try:
        token = await resolve_oauth_access_token(session, conn)
        secret = await session.get(WorkspaceConnectionSecret, conn.id)
        bundle = decode_secret_bundle(secret.secret_encrypted)
        creator = YandexEventCreator(token, conn.config["calendar_id"], scope=bundle.get("scope"))
        await creator.prepare(event)
        return creator, digest(secret.secret_encrypted)
    except (ProviderOAuthError, OAuthFlowError, ReauthRequired):
        conn.state = "reauth"
        raise ReauthRequired() from None


@with_db_session
async def destinations(task_id, version, context, session, *, inspect_link=False):
    identity = await task_service.action_actor(session, ActionType.UPDATE)
    _verify(context, [*identity[:2], task_id, version], 3600)
    task = await _task(session, identity, task_id, version)
    state = await _linked(session, identity[0], task_id)
    if state:
        if inspect_link and state == "synced" and _is_capability_enabled(get_capability(CAPABILITY)):
            from app.services.calendar.task_changes import editable_event

            try:
                editable = await editable_event(calendar_service, session, identity, task, context)
            except ReauthRequired:
                return {"linked": state, "reauth": True}
            except (CalendarError, PermissionError, PlannerConflict, PlannerUnavailable, CommandError):
                editable = None
            if editable:
                return {"linked": state, "editable": editable}
        return {"linked": state}
    if not _is_capability_enabled(get_capability(CAPABILITY)):
        return {"disabled": True}
    rows = await session.scalars(
        select(WorkspaceConnection)
        .where(
            WorkspaceConnection.tenant_id == identity[0],
            WorkspaceConnection.owner_user_id == identity[1],
            WorkspaceConnection.provider_id.in_(set(PROVIDER_LABELS) - await hidden_providers(session, identity[1])),
            WorkspaceConnection.is_active.is_(True),
        )
        .order_by(WorkspaceConnection.id)
    )
    choices = []
    for conn in rows:
        if conn.state != "verified" or not conn.config.get("calendar_id"):
            continue
        try:
            calendar_service._writable(conn, identity, task_create=True)
            if conn.config.get("calendar_api") == "rest":
                await _rest_grant(session, conn, task, identity)
        except (PermissionError, ReauthRequired):
            continue
        choices.append({"id": conn.id, "label": _destination(conn)})
    return {"choices": choices}


async def checked_event(service, session, identity, request, context):
    _verify(context, [*identity[:2], request.task_id, request.expected_version], 3600)
    task = await _task(session, identity, request.task_id, request.expected_version)
    if await _linked(session, identity[0], task.id):
        raise PlannerConflict("calendar_task_already_linked")
    spec = get_capability(CAPABILITY)
    if not _is_capability_enabled(spec):
        raise CommandDenied("calendar_capability_disabled")
    await _verify_member_grant(session, *identity[:2], spec)
    conn = await service._connection(session, request.connection_id, identity)
    service._writable(conn, identity, task_create=True)
    grant = None
    if conn.config.get("calendar_api") == "rest":
        try:
            grant = await _rest_grant(session, conn, task, identity, lock=True)
        except ReauthRequired:
            conn.state = "reauth"
            raise
    if not conn.config.get("calendar_id"):
        raise PermissionError("calendar_consent_required")
    event = request.event(task.title_encrypted)
    fingerprint = digest(
        [
            *identity[:2],
            task.id,
            task.version,
            conn.id,
            conn.account_key,
            conn.updated_at.isoformat(),
            _destination(conn),
            grant,
            event.model_dump(mode="json"),
        ]
    )
    return conn, event, fingerprint


@with_db_session
async def preview_task_event(service, request, context, session):
    identity = await task_service.action_actor(session, ActionType.UPDATE)
    conn, event, fingerprint = await checked_event(service, session, identity, request, context)
    return {
        "destination": _destination(conn),
        "title": event.title,
        "start": event.start.strftime("%d.%m.%Y %H:%M"),
        "end": event.end.strftime("%d.%m.%Y %H:%M"),
        "timezone": event.timezone,
        "confirmation": _serializer().dumps(fingerprint),
    }


@asynccontextmanager
async def confirm_task_event(service, session, identity, request, context, confirmation):
    """Keep task binding, approval and the caller's dispatch claim atomic."""
    conn, event, fingerprint = await checked_event(service, session, identity, request, context)
    _verify(confirmation, fingerprint, 600)
    if conn.config.get("calendar_api") != "rest":
        adapter = await service._adapter(session, conn, identity)
        command_id = await _bind_task_event(service, session, identity, request, conn, event, fingerprint)
        yield command_id, adapter, None
        return

    try:
        adapter, dispatch_grant = await _prepare_create(session, conn, event)
        # begin_nested flushes the rotated grant before creating the savepoint.
        # A later refusal must roll back even a fully approved but unclaimed command.
        async with session.begin_nested():
            command_id = await _bind_task_event(service, session, identity, request, conn, event, fingerprint)
            yield command_id, adapter, dispatch_grant
    except (CalendarError, CommandError, PermissionError, PlannerConflict, PlannerUnavailable):
        # Preflight came before the savepoint, or the claim was just rolled back.
        # Commit only the new credentials or reauthorization state, then report the refusal.
        await session.commit()
        raise


async def _bind_task_event(service, session, identity, request, conn, event, fingerprint):
    row = await service._new_event(session, conn, task_version=request.expected_version)
    session.add(
        TaskSourceLink(
            tenant_id=identity[0],
            task_id=request.task_id,
            source_object_id=row.source_object_id,
            relation=RELATION,
        )
    )
    row.proposal_encrypted = event.model_dump_json()
    command = await service._preview_command(
        session,
        conn,
        row,
        "upsert",
        "task-event:" + fingerprint,
        fingerprint,
        request.expected_version,
        canonical_task_id=request.task_id,
    )
    return command["id"]
