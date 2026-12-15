"""Read-only adapters for first-party planner/calendar and external work/CRM fixtures (P22-T93).

Guarantees:
- Strictly read-only: any write/transition attempt raises `WorkSourceWriteForbidden`.
- No local mirror schedules or upstream object cloning.
- Revoked/missing/expired credentials and hidden/restricted records fail closed with explicit
  availability states instead of returning an empty `available` list.
- Zero automatic retries on upstream mutations.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

from sqlalchemy import select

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
from app.models import CalendarEvent, SourceObject, WorkspaceConnection
from app.services.planner.canonical_tasks import task_service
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
    ) -> WorkDiscoveryPage:
        flt = filters or WorkDiscoveryFilter()
        tenant_id, actor_id, _ = await task_service.action_actor(session, ActionType.VIEW)
        records: list[AuthorizedWorkRecord] = []

        if scope in ("planner:mine", "planner:team"):
            view = "mine" if scope == "planner:mine" else "team"
            page = await task_service.list(limit=100, view=view, session=session)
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
        else:
            # calendar:workspace — first-party scheduled tasks in range plus actor-owned synced calendar metadata.
            now = datetime.now(timezone.utc)
            clamped_days = max(1, min(int(window_days), 90))
            end_date = (now + timedelta(days=clamped_days)).date()
            months: list[tuple[date, date]] = []
            cur_year, cur_month = now.year, now.month
            while True:
                first_day = date(cur_year, cur_month, 1)
                next_year = cur_year + (1 if cur_month == 12 else 0)
                next_month = 1 if cur_month == 12 else cur_month + 1
                next_day = date(next_year, next_month, 1)
                months.append((first_day, next_day))
                if next_day > end_date or len(months) >= 4:
                    break
                cur_year, cur_month = next_year, next_month

            seen_task_ids: set[int] = set()
            for first_day, next_day in months:
                start_utc = datetime(first_day.year, first_day.month, 1, tzinfo=timezone.utc) - timedelta(days=1)
                end_utc = datetime(next_day.year, next_day.month, 1, tzinfo=timezone.utc) + timedelta(days=1)
                cal_page = await task_service.calendar_range(
                    first_day=first_day,
                    next_day=next_day,
                    start_utc=start_utc,
                    end_utc=end_utc,
                    limit=100,
                    session=session,
                )
                for item in cal_page["items"]:
                    if item.id in seen_task_ids:
                        continue
                    seen_task_ids.add(item.id)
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

            # Also expose non-deleted CalendarEvent provenance owned by the actor (read-only metadata, no remote fetch).
            ev_rows = (
                await session.execute(
                    select(
                        CalendarEvent.id,
                        CalendarEvent.state,
                        CalendarEvent.origin,
                        SourceObject.connection_id,
                        SourceObject.external_id,
                    )
                    .join(
                        SourceObject,
                        (SourceObject.id == CalendarEvent.source_object_id)
                        & (SourceObject.tenant_id == CalendarEvent.tenant_id),
                    )
                    .join(
                        WorkspaceConnection,
                        (WorkspaceConnection.id == SourceObject.connection_id)
                        & (WorkspaceConnection.tenant_id == SourceObject.tenant_id),
                    )
                    .where(
                        CalendarEvent.tenant_id == tenant_id,
                        CalendarEvent.state != "deleted",
                        WorkspaceConnection.owner_user_id == actor_id,
                        WorkspaceConnection.state == "verified",
                    )
                    .order_by(CalendarEvent.id)
                    .limit(50)
                )
            ).all()
            for ev_id, ev_state, ev_origin, conn_id, ext_id in ev_rows:
                rec = AuthorizedWorkRecord(
                    provider_id=self.provider_id,
                    source_kind="calendar_event",
                    connection_id=int(conn_id),
                    external_id=f"event:{ev_id}",
                    source_key=f"calendar:{conn_id}:{ext_id}",
                    title=f"Событие календаря ({ev_origin}) #{ev_id}",
                    status=str(ev_state or "active"),
                    due_at=None,
                    evidence="first_party",
                    read_only=True,
                )
                if _matches_filter(rec, flt):
                    records.append(rec)

        page_items, next_cursor, truncated = _paginate(records, cursor=flt.cursor, limit=flt.limit)
        return WorkDiscoveryPage(
            provider_id=self.provider_id,
            scope=scope,
            availability=WorkSourceAvailability.AVAILABLE,
            items=page_items,
            next_cursor=next_cursor,
            truncated=truncated,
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
