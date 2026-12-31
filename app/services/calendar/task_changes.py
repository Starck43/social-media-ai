"""Authorization and stateless previews for changes to events created by a canonical task."""

from datetime import datetime
from typing import Literal

from pydantic import Field, StrictInt
from sqlalchemy import select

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


async def creation_proof(session, conn, task_id, actor):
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
        row.state != "synced"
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
    fingerprint = digest(
        [
            "task-change-v1",
            *identity[:2],
            request.model_dump(),
            destination,
            grant,
            receipt_id,
            version,
            external_id,
            snapshot,
        ]
    )
    return {
        **_display(after),
        "before": _display(before),
        "destination": destination,
        "change": request.change,
        "confirmation": _serializer().dumps(fingerprint),
    }, fingerprint
