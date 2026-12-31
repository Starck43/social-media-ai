"""Authorization and stateless previews for changes to events created by a canonical task."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from itsdangerous import BadData
from pydantic import Field, StrictInt
from sqlalchemy import select

from app.core.database import with_db_session
from app.integrations.calendar.transport import YANDEX_REST_ID
from app.models import BusinessCommand
from app.models.actions.business_command import BusinessCommandTarget
from app.models.calendar import CalendarEvent, SourceObject
from app.models.planner import TaskSourceLink
from app.schemas.business import BusinessSchema
from app.services.calendar.service import CAPABILITY, digest
from app.services.calendar.task_events import RELATION, TaskEvent, _serializer
from app.services.commands.registry import canonical_payload_hash
from app.services.planner.tasks import PlannerConflict


class ChangeRequest(BusinessSchema):
    task_id: StrictInt = Field(gt=0)
    expected_version: StrictInt = Field(gt=0)
    connection_id: StrictInt = Field(gt=0)
    event_id: StrictInt = Field(gt=0)
    change: Literal["update", "delete"]
    title: str | None = Field(default=None, min_length=1, max_length=500)
    start: str | None = None
    end: str | None = None
    timezone: str | None = None

    def desired(self):
        if self.change == "delete":
            if any(value is not None for value in (self.title, self.start, self.end, self.timezone)):
                raise ValueError("calendar_unexpected_fields")
            return None
        return TaskEvent(**self.model_dump(exclude={"change", "title", "event_id"})).event(self.title)


def check_receipt(command, task_id, event_id, actor):
    payload = command.payload
    refs = [f"calendar:{event_id}"]
    if (
        command.capability != CAPABILITY
        or command.actor_user_id != actor
        or command.approved_user_id != actor
        or command.target_refs != refs
        or payload.get("operation") != "upsert"
        or payload.get("canonical_task_id") != task_id
        or payload.get("event_id") != event_id
        or not payload.get("request_hash")
        or command.idempotency_key != "task-event:" + str(payload["request_hash"])
        or command.payload_hash != command.approved_payload_hash
        or command.payload_hash != canonical_payload_hash(CAPABILITY, refs, payload)
    ):
        raise PlannerConflict("calendar_creation_proof")


async def creation_proof(session, conn, task_id, actor, *, claimed=False):
    """A synced external event or a task link alone is never a write authorization."""
    rows = (
        await session.execute(
            select(CalendarEvent, SourceObject)
            .join(SourceObject, SourceObject.id == CalendarEvent.source_object_id)
            .join(TaskSourceLink, TaskSourceLink.source_object_id == SourceObject.id)
            .where(
                TaskSourceLink.tenant_id == conn.tenant_id,
                TaskSourceLink.task_id == task_id,
                TaskSourceLink.relation == RELATION,
                CalendarEvent.tenant_id == conn.tenant_id,
                SourceObject.tenant_id == conn.tenant_id,
            )
            .limit(2)
            .with_for_update()
        )
    ).all()
    if len(rows) != 1:
        raise PlannerConflict("calendar_task_binding")
    row, source = rows[0]
    if (
        row.state != ("unknown" if claimed else "synced")
        or row.origin != "local"
        or row.task_id is not None
        or source.connection_id != conn.id
        or not YANDEX_REST_ID.fullmatch(source.external_id)
    ):
        raise PlannerConflict("calendar_task_binding")
    commands = (
        await session.scalars(
            select(BusinessCommand)
            .join(BusinessCommandTarget, BusinessCommandTarget.command_id == BusinessCommand.id)
            .where(
                BusinessCommand.tenant_id == conn.tenant_id,
                BusinessCommand.connection_id == conn.id,
                BusinessCommand.capability == CAPABILITY,
                BusinessCommand.actor_user_id == actor,
                BusinessCommand.state == "succeeded",
                BusinessCommand.idempotency_key.startswith("task-event:"),
                BusinessCommandTarget.tenant_id == conn.tenant_id,
                BusinessCommandTarget.target_ref == f"calendar:{row.id}",
                BusinessCommandTarget.state == "succeeded",
                BusinessCommandTarget.provider_receipt == source.external_id,
            )
            .limit(2)
            .with_for_update()
        )
    ).all()
    if len(commands) != 1:
        raise PlannerConflict("calendar_creation_proof")
    check_receipt(commands[0], task_id, row.id, actor)
    return row, source, commands[0].id


def current_fields(snapshot, external_id):
    """Use the normalized T34 observation. Never round off seconds or convert all-day events."""
    if (
        snapshot.get("deleted") is not False
        or snapshot.get("external_id") != external_id
        or not snapshot.get("etag")
        or not YANDEX_REST_ID.fullmatch(external_id)
    ):
        raise PlannerConflict("calendar_stale_preview")
    try:
        payload = snapshot["payload"]
        start, end = payload["start"], payload["end"]
        zone = start["timeZone"]
        first, last = (datetime.fromisoformat(bound["dateTime"]) for bound in (start, end))
        if (
            not payload["summary"].strip()
            or zone != end["timeZone"]
            or any(t.second or t.microsecond or t.tzinfo is None for t in (first, last))
        ):
            raise ValueError
        return {
            "title": payload["summary"],
            "start": first.strftime("%Y-%m-%dT%H:%M"),
            "end": last.strftime("%Y-%m-%dT%H:%M"),
            "timezone": zone,
        }
    except (ValueError, KeyError, AttributeError, TypeError):
        raise PlannerConflict("calendar_unsupported_event") from None


def _display(fields):
    result = dict(fields)
    for key in ("start", "end"):
        result[key] = datetime.fromisoformat(fields[key]).strftime("%d.%m.%Y %H:%M")
    return result


def preview_change(request, *, identity, destination, grant, receipt_id, version, external_id, snapshot):
    before = current_fields(snapshot, external_id)
    desired = request.desired()
    after = before if desired is None else request.model_dump(include=set(before))
    if desired is not None and before == after:
        raise ValueError("calendar_unchanged")
    changed = [field for field in after if after[field] != before[field]]
    fingerprint = [
        _binding(request, identity, destination, grant, receipt_id, version, external_id),
        snapshot["etag"],
        changed,
    ]
    return {
        **_display(after),
        "before": _display(before),
        "destination": destination,
        "change": request.change,
        "confirmation": _serializer().dumps(fingerprint),
    }, fingerprint


async def change_target(service, session, identity, request, context, *, claimed=False):
    """Recheck access in the actor's transaction on both preview and confirmation."""
    from app.services.calendar.task_events import _rest_grant, _task, _verify
    from app.services.commands.ledger import CommandDenied, _is_capability_enabled, _verify_member_grant
    from app.services.commands.registry import get_capability

    _verify(context, [*identity[:2], request.task_id, request.expected_version], 3600)
    task = await _task(session, identity, request.task_id, request.expected_version)
    if task.owner_user_id != identity[1]:
        raise PermissionError("calendar_owner_required")
    spec = get_capability(CAPABILITY)
    if not _is_capability_enabled(spec):
        raise CommandDenied("calendar_capability_disabled")
    await _verify_member_grant(session, *identity[:2], spec)
    from app.services.calendar.contracts import ReauthRequired

    conn = await service._connection(session, request.connection_id, identity, verified=False)
    if conn.is_active and conn.provider_id == "yandex_calendar" and conn.state == "reauth":
        raise ReauthRequired()
    if not conn.is_active or conn.state != "verified":
        raise PermissionError("calendar_consent_required")
    if conn.config.get("calendar_api") != "rest" or not YANDEX_REST_ID.fullmatch(conn.config.get("calendar_id") or ""):
        raise PermissionError("calendar_consent_required")
    service._writable(conn, identity, task_create=True)
    grant = await _rest_grant(session, conn, task, identity, lock=True)
    row, source, receipt_id = await creation_proof(session, conn, task.id, identity[1], claimed=claimed)
    if row.id != request.event_id:
        raise PlannerConflict("calendar_task_binding")
    return conn, row, source, receipt_id, grant


def _binding(request, identity, destination, grant, proof, version, external_id):
    return digest(
        ["task-change-v1", *identity[:2], request.model_dump(), destination, grant, proof, version, external_id]
    )


async def _adapter(session, conn, source, *, transport=None):
    from app.integrations.calendar.yandex_event_changes import YandexEventChanges
    from app.integrations.oauth.service import OAuthFlowError, decode_secret_bundle
    from app.models import WorkspaceConnectionSecret
    from app.services.calendar.contracts import ReauthRequired
    from app.services.connections.provider_oauth import ProviderOAuthError, resolve_oauth_access_token

    try:
        token = await resolve_oauth_access_token(session, conn)
        secret = await session.get(WorkspaceConnectionSecret, conn.id)
        bundle = decode_secret_bundle(secret.secret_encrypted)
        adapter = YandexEventChanges(
            token, conn.config["calendar_id"], source.external_id, scope=bundle.get("scope"), transport=transport
        )
        return adapter, digest(secret.secret_encrypted)
    except (ProviderOAuthError, OAuthFlowError):
        conn.state = "reauth"
        raise ReauthRequired() from None


async def _observe(session, conn, source):
    adapter, grant = await _adapter(session, conn, source)
    snap = await adapter.snapshot()

    def bound(value):
        local, zone = value
        instant = datetime.fromisoformat(local).replace(tzinfo=ZoneInfo(zone))
        return {"dateTime": instant.isoformat(), "timeZone": zone}

    return (
        dict(
            external_id=source.external_id,
            etag=snap.revision,
            deleted=False,
            payload=dict(summary=snap.title, start=bound(snap.start), end=bound(snap.end)),
        ),
        grant,
    )


async def editable_event(service, session, identity, task, context):
    from app.services.calendar.task_events import _destination

    if task.owner_user_id != identity[1]:
        return None
    link = (
        await session.execute(
            select(CalendarEvent.id, SourceObject.connection_id)
            .join(SourceObject, CalendarEvent.source_object_id == SourceObject.id)
            .join(TaskSourceLink, TaskSourceLink.source_object_id == SourceObject.id)
            .where(
                TaskSourceLink.tenant_id == identity[0],
                TaskSourceLink.task_id == task.id,
                TaskSourceLink.relation == RELATION,
                CalendarEvent.tenant_id == identity[0],
                CalendarEvent.origin == "local",
                SourceObject.tenant_id == identity[0],
            )
            .limit(1)
        )
    ).first()
    if not link:
        return None
    target = ChangeRequest(
        task_id=task.id, expected_version=task.version, connection_id=link[1], event_id=link[0], change="delete"
    )
    conn, row, source, _, _ = await change_target(service, session, identity, target, context)
    snap, _ = await _observe(session, conn, source)
    return {
        **current_fields(snap, source.external_id),
        "connection_id": conn.id,
        "event_id": row.id,
        "destination": _destination(conn),
    }


@with_db_session
async def preview_task_change(service, request, context, session):
    from app.services.calendar.task_events import _destination
    from app.services.planner.canonical_tasks import task_service
    from app.types import ActionType

    identity = await task_service.action_actor(session, ActionType.UPDATE)
    request.desired()
    conn, row, source, proof, _ = await change_target(service, session, identity, request, context)
    snap, grant = await _observe(session, conn, source)
    result, _ = preview_change(
        request,
        identity=identity,
        destination=_destination(conn),
        grant=grant,
        receipt_id=proof,
        version=row.version,
        external_id=source.external_id,
        snapshot=snap,
    )
    return result


def _patch(request, fields):
    if request.change == "delete":
        if fields:
            raise PlannerConflict("calendar_stale_preview")
        return None
    changes = {}
    if "title" in fields:
        changes["summary"] = request.title
    for name in ("start", "end"):
        if name in fields or "timezone" in fields:
            changes[name] = {"date_time": getattr(request, name) + ":00", "time_zone": request.timezone}
    if not changes:
        raise PlannerConflict("calendar_stale_preview")
    return changes


@asynccontextmanager
async def confirm_change(service, session, identity, request, context, confirmation):
    """Never replace the revision the user saw with one fetched at dispatch."""
    from app.services.calendar.contracts import CalendarError, PreconditionFailed
    from app.services.calendar.task_events import _destination
    from app.services.commands.ledger import CommandError
    from app.services.planner.tasks import PlannerUnavailable

    request.desired()
    conn, row, source, proof, grant = await change_target(service, session, identity, request, context)
    try:
        binding, expected, fields = _serializer().loads(confirmation, max_age=600)
    except (BadData, TypeError, ValueError):
        raise PlannerConflict("calendar_stale_preview") from None
    if binding != _binding(request, identity, _destination(conn), grant, proof, row.version, source.external_id):
        raise PlannerConflict("calendar_stale_preview")
    patch = _patch(request, fields)
    key = digest([binding, expected, fields])
    try:
        guard = _ChangeTransport(
            service, request, context, identity[:2], proof, source.external_id, conn.config["calendar_id"]
        )
        adapter, dispatch_grant = await _adapter(session, conn, source, transport=guard)
        await adapter.prepare("patch" if request.change == "update" else "delete", expected=expected, changes=patch)
        async with session.begin_nested():
            command = await service._preview_command(
                session,
                conn,
                row,
                request.change,
                "task-change:" + key,
                key,
                request.expected_version,
                canonical_task_id=request.task_id,
            )
            await service.ledger.approve_command(
                command["id"], expected_payload_hash=command["payload_hash"], session=session
            )
            guard.claim = (command["id"], command["payload_hash"], dispatch_grant)
            yield command["id"], adapter, dispatch_grant
    except (CalendarError, CommandError, PermissionError, PlannerConflict, PlannerUnavailable) as exc:
        await session.commit()
        if isinstance(exc, PreconditionFailed):
            raise PlannerConflict("calendar_stale_preview") from None
        raise


class ChangeRevoked(Exception):
    """Local authorization was lost before mutation I/O."""


class _ChangeTransport:
    """Fence the actual mutation after the adapter's final provider reads."""

    def __init__(self, service, change, context, actor, proof, event_id, calendar_id):
        from app.integrations.calendar.transport import CalendarTransport

        self.transport = CalendarTransport()
        self.service, self.change, self.context = service, change, context
        self.actor, self.proof = actor, proof
        self.event_id, self.calendar_id = event_id, calendar_id
        self.claim = None
        self.observed_at = None
        self.last_read = None

    async def request(self, method, url, **kwargs):
        from app.core.database import async_session_maker
        from app.integrations.calendar.transport import YANDEX_CALENDAR_API
        from app.models import ConnectorProvider
        from app.services.calendar.contracts import CalendarError
        from app.services.commands.ledger import CommandError
        from app.services.planner.canonical_tasks import task_service
        from app.services.planner.tasks import PlannerUnavailable
        from app.types import ActionType

        if method == "GET":
            # Separate the three preparation reads from the four dispatch requests.
            if self.claim and self.last_read is not None:
                await asyncio.sleep(max(0, 1.01 - (asyncio.get_running_loop().time() - self.last_read)))
                self.last_read = None
            response = await self.transport.request(method, url, **kwargs)
            if self.claim:
                self.observed_at = asyncio.get_running_loop().time()
            else:
                self.last_read = asyncio.get_running_loop().time()
            return response

        claim, self.claim = self.claim, None
        if (
            not claim
            or url != YANDEX_CALENDAR_API + "/events/" + self.event_id
            or method != ("PATCH" if self.change.change == "update" else "DELETE")
        ):
            raise ChangeRevoked()
        command_id, expected_hash, expected_grant = claim
        async with async_session_maker() as session, session.begin():
            try:
                identity = await task_service.action_actor(session, ActionType.UPDATE)
                if identity[:2] != self.actor:
                    raise ChangeRevoked()
                await session.get(ConnectorProvider, "yandex_calendar", with_for_update={"read": True})
                conn, row, source, proof, grant = await change_target(
                    self.service, session, identity, self.change, self.context, claimed=True
                )
                cmd = await session.get(BusinessCommand, command_id, with_for_update=True)
                if (
                    not cmd
                    or cmd.state != "claimed"
                    or cmd.tenant_id != identity[0]
                    or cmd.actor_user_id != identity[1]
                    or cmd.approved_user_id != identity[1]
                    or cmd.connection_id != conn.id
                    or cmd.capability != CAPABILITY
                    or cmd.approved_payload_hash != expected_hash
                    or cmd.payload_hash != expected_hash
                    or canonical_payload_hash(cmd.capability, cmd.target_refs, cmd.payload) != expected_hash
                    or not cmd.approval_expires_at
                    or cmd.approval_expires_at <= datetime.now(timezone.utc)
                    or row.version != cmd.payload["version"]
                    or source.external_id != self.event_id
                    or proof != self.proof
                    or conn.config["calendar_id"] != self.calendar_id
                    or grant != expected_grant
                ):
                    raise ChangeRevoked()
            except (CalendarError, CommandError, PermissionError, PlannerUnavailable, PlannerConflict):
                raise ChangeRevoked() from None
            # Never send a mutation using a snapshot aged by local lock contention.
            from app.services.commands.ledger import _is_capability_enabled
            from app.services.commands.registry import get_capability

            if (
                self.observed_at is None
                or asyncio.get_running_loop().time() - self.observed_at > 2
                or not _is_capability_enabled(get_capability(CAPABILITY))
            ):
                raise ChangeRevoked()
            try:
                self.service._writable(conn, identity, task_create=True)
            except PermissionError:
                raise ChangeRevoked() from None
            # Keep the local locks through the bounded provider request.
            return await self.transport.request(method, url, **kwargs)
