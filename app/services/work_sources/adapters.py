"""Read-only adapters for first-party planner/calendar and external work/CRM fixtures (P22-T93).

Guarantees:
- Strictly read-only: any write/transition attempt raises `WorkSourceWriteForbidden`.
- No local mirror schedules or upstream object cloning.
- Revoked/missing/expired credentials and hidden/restricted records fail closed with explicit
  availability states instead of returning an empty `available` list.
- Zero automatic retries on upstream mutations.
"""

from __future__ import annotations

import hmac
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from sqlalchemy import select

from app.core.config import settings
from app.integrations.bitrix24.crm_read import CrmReadGate, resolve_gate
from app.integrations.catalog.task_capabilities import Direction, ResourceKind
from app.integrations.external_tasks.contract import (
    ExternalTaskError,
    ExternalTaskRef,
    ProviderUnavailable,
    SourceAvailability,
)
from app.integrations.task_resource_pins import WorkspaceConnectionPin
from app.integrations.task_resources import ResolutionIssue, ResourceSelection, ScopedResource, resolve_task_resource
from app.models import WorkspaceConnection
from app.services.calendar.service import calendar_service
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.types import ActionType

from .contracts import (
    AuthorizedWorkRecord,
    WorkDiscoveryFilter,
    WorkDiscoveryPage,
    WorkSourceAvailability,
    WorkSourceError,
    WorkSourceReauthRequired,
    WorkSourceRecordRestricted,
    WorkSourceUnavailable,
    WorkSourceWriteForbidden,
)


def _matches_filter(record: AuthorizedWorkRecord, flt: WorkDiscoveryFilter) -> bool:
    if flt.status != "all":
        norm = (record.status or "").strip().lower()
        is_done = norm in {"done", "completed", "closed", "cancelled", "canceled"}
        if flt.status == "done" and not is_done:
            return False
        if flt.status == "open" and is_done:
            return False
    if flt.query:
        q = flt.query.lower()
        if q not in record.title.lower() and q not in record.external_id.lower():
            return False
    return True


def _paginate(
    records: list[AuthorizedWorkRecord],
    *,
    cursor: str | None,
    limit: int,
) -> tuple[tuple[AuthorizedWorkRecord, ...], str | None, bool]:
    start = 0
    if cursor:
        for idx, rec in enumerate(records):
            if rec.external_id == cursor:
                start = idx
                break
        else:
            start = len(records)
    page = records[start : start + limit]
    truncated = (start + limit) < len(records)
    next_cursor = records[start + limit].external_id if truncated else None
    return tuple(page), next_cursor, truncated


async def _selected_events(session, identity, start, end):
    """Keep provider IDs and event details out of shared TaskRun provenance."""
    records = []
    selected = None
    availability = WorkSourceAvailability.AVAILABLE
    while start < end:
        stop = min(start + timedelta(days=30), end)
        try:
            page = await calendar_service.events_range(session=session, start=start, end=stop)
        except PlannerConflict as exc:
            if str(exc) != "calendar_choice_required":
                raise
            if selected is None:
                return [], availability, False
            raise WorkSourceUnavailable("calendar_choice_changed") from None
        except PlannerUnavailable:
            return [], WorkSourceAvailability.UNAVAILABLE, True
        if page["state"] != "available":
            # Legacy CalDAV inventory lacks occurrence dates and cannot prove range coverage.
            if page["state"] == "reauth":
                return [], WorkSourceAvailability.REAUTH_REQUIRED, True
            return [], WorkSourceAvailability.UNAVAILABLE, True

        if selected is not None and page["connection_id"] != selected:
            raise WorkSourceUnavailable("calendar_choice_changed")
        selected = page["connection_id"]
        duplicates = {}
        for item in page["items"]:
            when = datetime.fromisoformat(item["when"].replace("Z", "+00:00"))
            if not start <= when < stop:
                raise WorkSourceUnavailable("invalid_calendar_response")
            # Google projects starts and titles only. Distinguish simultaneous occurrences.
            key = item.get("id")
            if not key:
                signature = (item["title"], item["when"])
                duplicates[signature] = duplicates.get(signature, 0) + 1
                key = (*signature, duplicates[signature])
            payload = json.dumps(["calendar", *identity[:2], selected, key]).encode()
            token = hmac.digest(settings.SECRET_KEY.encode(), payload, "sha256").hex()
            records.append(
                AuthorizedWorkRecord(
                    provider_id="planner",
                    source_kind="calendar_event",
                    connection_id=selected,
                    external_id=f"event:{token}",
                    source_key=f"calendar:{token}",
                    title=item["title"],
                    status="active",
                    due_at=when.astimezone(timezone.utc).isoformat(),
                    evidence="live",
                )
            )
        if not page["complete"]:
            return records, availability, True
        start = stop
    return records, availability, False


class FirstPartyPlannerCalendarAdapter:
    """Read-only discovery over existing first-party planner tasks and workspace calendar range."""

    provider_id = "planner"

    async def discover(
        self,
        session: Any,
        *,
        scope: Literal["planner:mine", "planner:team", "calendar:workspace"] = "planner:mine",
        filters: WorkDiscoveryFilter | None = None,
        window_days: int = 30,
        window: tuple[datetime, datetime] | None = None,
        principal: tuple[int, int] | None = None,
    ) -> WorkDiscoveryPage:
        flt = filters or WorkDiscoveryFilter()
        identity = await task_service.action_actor(session, ActionType.VIEW)
        if principal is not None and principal != identity[:2]:
            raise PermissionError("planner_scope_mismatch")
        tenant_id = identity[0]
        availability = WorkSourceAvailability.AVAILABLE
        incomplete = False
        records: list[AuthorizedWorkRecord] = []

        if scope in ("planner:mine", "planner:team"):
            view = "mine" if scope == "planner:mine" else "team"
            page = await task_service.list(limit=100, view=view, session=session)
            incomplete = bool(page.get("next_before_id"))
            for item in page["items"]:
                due = item.due_at.isoformat() if item.due_at else (item.due_date.isoformat() if item.due_date else None)
                rec = AuthorizedWorkRecord(
                    provider_id=self.provider_id,
                    source_kind="planner_task",
                    connection_id=None,
                    external_id=str(item.id),
                    source_key=f"planner:task:{tenant_id}:{item.id}",
                    title=item.title,
                    status=item.status,
                    due_at=due,
                    evidence="first_party",
                    read_only=True,
                )
                if _matches_filter(rec, flt):
                    records.append(rec)
        elif scope == "calendar:workspace":
            from app.services.task_execution_plans import _permits

            # Query only the run's UTC interval. The planner API accepts calendar months,
            # so narrow date-only deadlines after reading each intersecting month.
            if window is None:
                start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
                end = start + timedelta(days=max(1, min(int(window_days), 90)))
            else:
                start, end = window
            if end <= start:
                raise ValueError("invalid_calendar_range")
            if end - start > timedelta(days=90):
                end = start + timedelta(days=90)
                incomplete = True
            first_day = start.date().replace(day=1)
            while first_day < end.date():
                next_day = first_day.replace(
                    year=first_day.year + (first_day.month == 12), month=first_day.month % 12 + 1
                )
                start_utc = max(start, datetime.combine(first_day, datetime.min.time(), timezone.utc))
                end_utc = min(end, datetime.combine(next_day, datetime.min.time(), timezone.utc))
                cal_page = await task_service.calendar_range(
                    first_day=first_day,
                    next_day=next_day,
                    start_utc=start_utc,
                    end_utc=end_utc,
                    limit=100,
                    session=session,
                )
                incomplete |= bool(cal_page.get("next_before_id"))
                first_day = next_day
                for item in cal_page["items"]:
                    if item.due_at is None and not (item.due_date and start.date() <= item.due_date < end.date()):
                        continue
                    due = (
                        item.due_at.isoformat()
                        if item.due_at
                        else (item.due_date.isoformat() if item.due_date else None)
                    )
                    rec = AuthorizedWorkRecord(
                        provider_id=self.provider_id,
                        source_kind="calendar_event",
                        connection_id=None,
                        external_id=f"task:{item.id}",
                        source_key=f"planner:calendar:{tenant_id}:{item.id}",
                        title=item.title,
                        status=item.status,
                        due_at=due,
                        evidence="first_party",
                        read_only=True,
                    )
                    if _matches_filter(rec, flt):
                        records.append(rec)

            # A workspace calendar is an optional projection of the current actor's
            # primary calendar. It never authorizes enumerating other connections.
            if _permits(identity, "source", ActionType.VIEW) and flt.status != "done":
                events, availability, partial = await _selected_events(session, identity, start, end)
                incomplete |= partial
                records.extend(item for item in events if _matches_filter(item, flt))
            records.sort(key=lambda item: (item.due_at or "", item.external_id))
        else:
            raise ValueError("invalid_work_scope")

        page_items, next_cursor, truncated = _paginate(records, cursor=flt.cursor, limit=flt.limit)
        return WorkDiscoveryPage(
            provider_id=self.provider_id,
            scope=scope,
            availability=availability,
            items=page_items,
            next_cursor=next_cursor,
            truncated=truncated or incomplete,
            read_only=True,
            evidence="first_party",
        )


class ExternalWorkReadAdapter:
    """Strictly read-only wrapper over a reviewed external task fixture/read adapter."""

    def __init__(
        self,
        *,
        provider_id: str,
        adapter: Any,
        capability_id: str = "bitrix24.external_tasks.list",
        crm_gate: CrmReadGate | None = None,
    ) -> None:
        self.provider_id = provider_id
        self._adapter = adapter
        self._capability_id = capability_id
        self._crm_gate = crm_gate

    async def transition(self, *args: Any, **kwargs: Any) -> None:
        """External mutations are strictly forbidden on P22-T93 read-only adapters."""
        raise WorkSourceWriteForbidden("external_write_forbidden", provider_id=self.provider_id)

    async def _authorize_connection(
        self,
        session: Any,
        *,
        tenant_id: int,
        actor_id: int,
        connection_id: int,
        credential_pin: WorkspaceConnectionPin | None,
    ) -> WorkspaceConnection:
        gate = self._crm_gate or resolve_gate()
        if self.provider_id == "bitrix24" and not gate.permitted:
            raise WorkSourceUnavailable(
                "crm_read_gate_closed",
                availability=WorkSourceAvailability.PROVIDER_DISABLED,
                provider_id=self.provider_id,
            )

        if session is None:
            return None  # type: ignore[return-value]

        conn = await session.scalar(
            select(WorkspaceConnection).where(
                WorkspaceConnection.id == connection_id,
                WorkspaceConnection.tenant_id == tenant_id,
                WorkspaceConnection.owner_user_id == actor_id,
            )
        )
        if conn is None:
            raise WorkSourceUnavailable("connection_not_found", provider_id=self.provider_id)
        if conn.state == "reauth":
            raise WorkSourceReauthRequired("connection_reauth_required", provider_id=self.provider_id)
        if conn.state == "disabled":
            raise WorkSourceUnavailable(
                "connection_disabled",
                availability=WorkSourceAvailability.PROVIDER_DISABLED,
                provider_id=self.provider_id,
            )
        if conn.state != "verified":
            raise WorkSourceUnavailable("connection_unverified", provider_id=self.provider_id)

        pin = credential_pin or WorkspaceConnectionPin.from_connection(conn)
        resolved = await resolve_task_resource(
            session,
            tenant_id=tenant_id,
            actor_id=actor_id,
            capability_id=self._capability_id,
            direction=Direction.READ,
            selection=ResourceSelection(ResourceKind.CRM, connection_id, path=None, credential_pin=pin),
            canonical_vk=True,
        )
        if isinstance(resolved, ResolutionIssue):
            if resolved == ResolutionIssue.REAUTH:
                raise WorkSourceReauthRequired("connection_reauth_required", provider_id=self.provider_id)
            raise WorkSourceUnavailable(resolved.value, provider_id=self.provider_id)
        if not isinstance(resolved, ScopedResource):
            raise WorkSourceUnavailable("resource_unavailable", provider_id=self.provider_id)
        return conn

    def _translate_error(self, exc: Exception) -> WorkSourceError:
        if isinstance(exc, WorkSourceError):
            return exc
        if isinstance(exc, ProviderUnavailable):
            if exc.availability == SourceAvailability.REAUTH_REQUIRED:
                return WorkSourceReauthRequired(exc.code, provider_id=self.provider_id)
            return WorkSourceUnavailable(exc.code, provider_id=self.provider_id)
        if isinstance(exc, ExternalTaskError):
            return WorkSourceUnavailable(exc.code, provider_id=self.provider_id)
        return WorkSourceUnavailable("provider_error", provider_id=self.provider_id)

    async def discover(
        self,
        session: Any,
        *,
        tenant_id: int,
        actor_id: int,
        connection_id: int,
        credential_pin: WorkspaceConnectionPin | None = None,
        filters: WorkDiscoveryFilter | None = None,
    ) -> WorkDiscoveryPage:
        flt = filters or WorkDiscoveryFilter()
        await self._authorize_connection(
            session,
            tenant_id=tenant_id,
            actor_id=actor_id,
            connection_id=connection_id,
            credential_pin=credential_pin,
        )
        try:
            raw_page = await self._adapter.list_tasks(connection_id, cursor=None, limit=100)
        except Exception as exc:  # noqa: BLE001
            raise self._translate_error(exc) from None

        if raw_page.availability == SourceAvailability.REAUTH_REQUIRED:
            raise WorkSourceReauthRequired("source_reauth_required", provider_id=self.provider_id)
        if raw_page.availability != SourceAvailability.AVAILABLE:
            raise WorkSourceUnavailable(f"source_{raw_page.availability.value}", provider_id=self.provider_id)

        evidence: Literal["first_party", "fixture", "live"] = (
            "fixture" if getattr(self._adapter, "evidence", None) == "fixture" else "live"
        )
        records: list[AuthorizedWorkRecord] = []
        for item in raw_page.items:
            rec = AuthorizedWorkRecord(
                provider_id=self.provider_id,
                source_kind="external_task",
                connection_id=connection_id,
                external_id=item.ref.external_id,
                source_key=item.ref.key,
                title=item.title,
                status=item.status,
                due_at=item.due_at.isoformat() if getattr(item, "due_at", None) else None,
                upstream_url=getattr(item, "url", None),
                evidence=evidence,
                read_only=True,
            )
            if _matches_filter(rec, flt):
                records.append(rec)

        page_items, next_cursor, truncated = _paginate(records, cursor=flt.cursor, limit=flt.limit)
        return WorkDiscoveryPage(
            provider_id=self.provider_id,
            scope=f"{self.provider_id}:{connection_id}",
            availability=WorkSourceAvailability.AVAILABLE,
            items=page_items,
            next_cursor=next_cursor,
            truncated=truncated,
            read_only=True,
            evidence=evidence,
        )

    async def get_record(
        self,
        session: Any,
        *,
        tenant_id: int,
        actor_id: int,
        connection_id: int,
        external_id: str,
        credential_pin: WorkspaceConnectionPin | None = None,
    ) -> AuthorizedWorkRecord:
        await self._authorize_connection(
            session,
            tenant_id=tenant_id,
            actor_id=actor_id,
            connection_id=connection_id,
            credential_pin=credential_pin,
        )
        ref = ExternalTaskRef(connection_id=connection_id, external_id=external_id)
        try:
            detail = await self._adapter.get_task(ref)
        except ProviderUnavailable as exc:
            if exc.availability == SourceAvailability.REAUTH_REQUIRED:
                raise WorkSourceReauthRequired(exc.code, provider_id=self.provider_id) from None
            raise WorkSourceRecordRestricted("record_restricted_or_missing", provider_id=self.provider_id) from None
        except Exception as exc:  # noqa: BLE001
            raise self._translate_error(exc) from None

        summary = detail.summary
        evidence: Literal["first_party", "fixture", "live"] = (
            "fixture" if getattr(self._adapter, "evidence", None) == "fixture" else "live"
        )
        return AuthorizedWorkRecord(
            provider_id=self.provider_id,
            source_kind="external_task",
            connection_id=connection_id,
            external_id=summary.ref.external_id,
            source_key=summary.ref.key,
            title=summary.title,
            status=summary.status,
            due_at=summary.due_at.isoformat() if getattr(summary, "due_at", None) else None,
            upstream_url=getattr(summary, "url", None),
            evidence=evidence,
            read_only=True,
        )
