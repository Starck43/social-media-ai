"""Secret-free provider & account inventory for work and calendar task sources (P22-T93).

Rules:
- First-party planner and calendar scopes are available whenever the active actor holds planner access.
- External providers (Jira Cloud, Slack, Bitrix24, 1C, Google/Yandex calendars) are reported honestly:
  - Unverified / unconfigured providers -> `unavailable`
  - Revoked / expired / reauth connections -> `reauth_required`
  - Unactivated / gated-off providers -> `provider_disabled`
- Never returns raw secrets, tokens, webhook URLs, or raw account keys.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select

from app.integrations.bitrix24.crm_read import CrmReadGate, resolve_gate
from app.integrations.catalog.task_capabilities import Direction, ResourceKind
from app.integrations.task_resource_pins import WorkspaceConnectionPin
from app.integrations.task_resources import ResourceSelection, ScopedResource, resolve_task_resource
from app.models import WorkspaceConnection, WorkspaceConnectionSecret
from app.services.connections.visibility import connection_visible_clause, hidden_providers
from app.services.planner.canonical_tasks import task_service
from app.types import ActionType

from .contracts import WorkProviderAccountChoice, WorkProviderInventoryEntry, WorkSourceAvailability

_PROVIDER_SPECS: tuple[tuple[str, str, str], ...] = (
    ("google_calendar", "Google Календарь", "external_calendar"),
    ("yandex_calendar", "Яндекс Календарь", "external_calendar"),
    ("bitrix24", "Битрикс24 (CRM и задачи)", "crm"),
    ("jira_cloud", "Jira Cloud", "external_work"),
    ("slack", "Slack", "external_work"),
    ("onec", "1С", "crm"),
)

_BITRIX_PROVIDER_ALIASES = frozenset({"bitrix24"})
_JIRA_PROVIDER_ALIASES = frozenset({"jira", "jira_cloud"})
_SLACK_PROVIDER_ALIASES = frozenset({"slack"})
_ONEC_PROVIDER_ALIASES = frozenset({"onec", "1c"})
_GCAL_PROVIDER_ALIASES = frozenset({"google_calendar"})
_YCAL_PROVIDER_ALIASES = frozenset({"yandex_calendar"})

_ALIAS_MAP: dict[str, frozenset[str]] = {
    "bitrix24": _BITRIX_PROVIDER_ALIASES,
    "jira_cloud": _JIRA_PROVIDER_ALIASES,
    "slack": _SLACK_PROVIDER_ALIASES,
    "onec": _ONEC_PROVIDER_ALIASES,
    "google_calendar": _GCAL_PROVIDER_ALIASES,
    "yandex_calendar": _YCAL_PROVIDER_ALIASES,
}


def _safe_label(row: WorkspaceConnection, fallback: str) -> str:
    label = (row.label or "").strip()
    if label:
        return label[:160]
    return f"{fallback} #{row.id}"


def _secret_expired(secret: WorkspaceConnectionSecret | None, now: datetime) -> bool:
    if secret is None:
        return True
    expires_at = getattr(secret, "expires_at", None)
    if expires_at is None:
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at <= now


async def first_party_planner_choices(
    session: Any,
    *,
    tenant_id: int,
    actor_id: int,
) -> list[dict[str, Any]]:
    """Authorized first-party planner and calendar read choices for the active workspace."""
    identity = await task_service.action_actor(session, ActionType.VIEW)
    if (identity[0], identity[1]) != (tenant_id, actor_id):
        raise PermissionError("planner_scope_mismatch")

    return [
        {
            "label": "Мои задачи планировщика",
            "provider": "planner",
            "resource_kind": ResourceKind.PLANNER_CALENDAR.value,
            "operations": ["planner.read_calendar"],
            "binding": {
                "resource_id": tenant_id,
                "capability": "planner.calendar.read",
                "path": "planner:mine",
                "credential_pin": None,
            },
        },
        {
            "label": "Календарь рабочего пространства",
            "provider": "planner",
            "resource_kind": ResourceKind.PLANNER_CALENDAR.value,
            "operations": ["planner.read_calendar"],
            "binding": {
                "resource_id": tenant_id,
                "capability": "planner.calendar.read",
                "path": "calendar:workspace",
                "credential_pin": None,
            },
        },
    ]


async def inventory_work_and_calendar_providers(
    session: Any,
    *,
    tenant_id: int,
    actor_id: int,
    include_external_connections: bool = True,
    crm_gate: CrmReadGate | None = None,
) -> list[WorkProviderInventoryEntry]:
    """Return an honest, secret-free inventory of planner, calendar, and external work/CRM providers."""
    active_crm_gate = crm_gate or resolve_gate()
    now = datetime.now(timezone.utc)

    entries: list[WorkProviderInventoryEntry] = [
        WorkProviderInventoryEntry(
            provider_id="planner",
            label="Планировщик и календарь пространства",
            category="planner_calendar",
            availability=WorkSourceAvailability.AVAILABLE,
            reason="first_party_ready",
            selectable=True,
            read_only=True,
            fixture_only=False,
        )
    ]

    rows: list[WorkspaceConnection] = []
    secrets_by_conn: dict[int, WorkspaceConnectionSecret] = {}
    hidden = await hidden_providers(session, actor_id)
    if include_external_connections:
        all_aliases = {alias for key, aliases in _ALIAS_MAP.items() if key not in hidden for alias in aliases}
        rows = list(
            await session.scalars(
                select(WorkspaceConnection)
                .where(
                    WorkspaceConnection.tenant_id == tenant_id,
                    WorkspaceConnection.owner_user_id == actor_id,
                    WorkspaceConnection.provider_id.in_(all_aliases),
                    connection_visible_clause(hidden),
                )
                .order_by(WorkspaceConnection.id)
            )
        )
        if rows:
            conn_ids = [int(row.id) for row in rows]
            secret_rows = list(
                await session.scalars(
                    select(WorkspaceConnectionSecret).where(WorkspaceConnectionSecret.connection_id.in_(conn_ids))
                )
            )
            secrets_by_conn = {int(sec.connection_id): sec for sec in secret_rows}

    for provider_id, label, category in _PROVIDER_SPECS:
        if provider_id in hidden:
            continue
        aliases = _ALIAS_MAP[provider_id]
        provider_rows = [row for row in rows if row.provider_id in aliases]
        accounts: list[WorkProviderAccountChoice] = []

        if provider_id == "bitrix24":
            for row in provider_rows:
                sec = secrets_by_conn.get(int(row.id))
                if row.state == "reauth" or (row.state == "verified" and _secret_expired(sec, now)):
                    accounts.append(
                        WorkProviderAccountChoice(
                            connection_id=int(row.id),
                            label=_safe_label(row, label),
                            availability=WorkSourceAvailability.REAUTH_REQUIRED,
                            reason="connection_reauth_required",
                            selectable=False,
                        )
                    )
                elif row.state == "disabled":
                    accounts.append(
                        WorkProviderAccountChoice(
                            connection_id=int(row.id),
                            label=_safe_label(row, label),
                            availability=WorkSourceAvailability.PROVIDER_DISABLED,
                            reason="connection_disabled",
                            selectable=False,
                        )
                    )
                elif row.state != "verified":
                    accounts.append(
                        WorkProviderAccountChoice(
                            connection_id=int(row.id),
                            label=_safe_label(row, label),
                            availability=WorkSourceAvailability.UNAVAILABLE,
                            reason="connection_unverified",
                            selectable=False,
                        )
                    )
                elif not active_crm_gate.permitted:
                    accounts.append(
                        WorkProviderAccountChoice(
                            connection_id=int(row.id),
                            label=_safe_label(row, label),
                            availability=WorkSourceAvailability.PROVIDER_DISABLED,
                            reason="crm_read_gate_closed",
                            selectable=False,
                        )
                    )
                else:
                    pin = WorkspaceConnectionPin.from_connection(row)
                    selection = ResourceSelection(ResourceKind.CRM, int(row.id), path=None, credential_pin=pin)
                    resolved = await resolve_task_resource(
                        session,
                        tenant_id=tenant_id,
                        actor_id=actor_id,
                        capability_id="bitrix24.external_tasks.list",
                        direction=Direction.READ,
                        selection=selection,
                        canonical_vk=True,
                    )
                    if isinstance(resolved, ScopedResource):
                        accounts.append(
                            WorkProviderAccountChoice(
                                connection_id=int(row.id),
                                label=_safe_label(row, label),
                                availability=WorkSourceAvailability.AVAILABLE,
                                reason="fixture_read_ready" if active_crm_gate.fixture_only else "crm_read_ready",
                                selectable=True,
                            )
                        )
                    else:
                        accounts.append(
                            WorkProviderAccountChoice(
                                connection_id=int(row.id),
                                label=_safe_label(row, label),
                                availability=WorkSourceAvailability.UNAVAILABLE,
                                reason=getattr(resolved, "value", "resource_unavailable"),
                                selectable=False,
                            )
                        )

            if any(acc.selectable for acc in accounts):
                availability = WorkSourceAvailability.AVAILABLE
                reason = "fixture_read_ready" if active_crm_gate.fixture_only else "crm_read_ready"
                selectable = True
            elif any(acc.availability == WorkSourceAvailability.REAUTH_REQUIRED for acc in accounts):
                availability = WorkSourceAvailability.REAUTH_REQUIRED
                reason = "connection_reauth_required"
                selectable = False
            elif not active_crm_gate.permitted:
                availability = WorkSourceAvailability.PROVIDER_DISABLED
                reason = "crm_read_gate_closed"
                selectable = False
            else:
                availability = WorkSourceAvailability.UNAVAILABLE
                reason = "no_verified_connection"
                selectable = False

            entries.append(
                WorkProviderInventoryEntry(
                    provider_id=provider_id,
                    label=label,
                    category=category,  # type: ignore[arg-type]
                    availability=availability,
                    reason=reason,
                    selectable=selectable,
                    read_only=True,
                    fixture_only=active_crm_gate.fixture_only,
                    accounts=tuple(accounts),
                )
            )
            continue

        if provider_id == "jira_cloud":
            for row in provider_rows:
                sec = secrets_by_conn.get(int(row.id))
                if row.state == "reauth" or (row.state == "verified" and _secret_expired(sec, now)):
                    accounts.append(
                        WorkProviderAccountChoice(
                            connection_id=int(row.id),
                            label=_safe_label(row, label),
                            availability=WorkSourceAvailability.REAUTH_REQUIRED,
                            reason="connection_reauth_required",
                            selectable=False,
                        )
                    )
                elif row.state != "verified":
                    accounts.append(
                        WorkProviderAccountChoice(
                            connection_id=int(row.id),
                            label=_safe_label(row, label),
                            availability=WorkSourceAvailability.UNAVAILABLE,
                            reason="connection_unverified",
                            selectable=False,
                        )
                    )
                else:
                    accounts.append(
                        WorkProviderAccountChoice(
                            connection_id=int(row.id),
                            label=_safe_label(row, label),
                            availability=WorkSourceAvailability.PROVIDER_DISABLED,
                            reason="jira_live_not_activated",
                            selectable=False,
                        )
                    )

            if any(acc.availability == WorkSourceAvailability.REAUTH_REQUIRED for acc in accounts):
                availability = WorkSourceAvailability.REAUTH_REQUIRED
                reason = "connection_reauth_required"
            else:
                availability = WorkSourceAvailability.PROVIDER_DISABLED
                reason = "jira_live_not_activated"

            entries.append(
                WorkProviderInventoryEntry(
                    provider_id=provider_id,
                    label=label,
                    category=category,  # type: ignore[arg-type]
                    availability=availability,
                    reason=reason,
                    selectable=False,
                    read_only=True,
                    fixture_only=True,
                    accounts=tuple(accounts),
                )
            )
            continue

        # Slack, 1C, Google Calendar, Yandex Calendar: never silently widened; unverified or not activated.
        for row in provider_rows:
            sec = secrets_by_conn.get(int(row.id))
            if row.state == "reauth" or (row.state == "verified" and _secret_expired(sec, now)):
                accounts.append(
                    WorkProviderAccountChoice(
                        connection_id=int(row.id),
                        label=_safe_label(row, label),
                        availability=WorkSourceAvailability.REAUTH_REQUIRED,
                        reason="connection_reauth_required",
                        selectable=False,
                    )
                )
            else:
                accounts.append(
                    WorkProviderAccountChoice(
                        connection_id=int(row.id),
                        label=_safe_label(row, label),
                        availability=WorkSourceAvailability.UNAVAILABLE,
                        reason="provider_unverified",
                        selectable=False,
                    )
                )

        availability = (
            WorkSourceAvailability.REAUTH_REQUIRED
            if any(acc.availability == WorkSourceAvailability.REAUTH_REQUIRED for acc in accounts)
            else WorkSourceAvailability.UNAVAILABLE
        )
        entries.append(
            WorkProviderInventoryEntry(
                provider_id=provider_id,
                label=label,
                category=category,  # type: ignore[arg-type]
                availability=availability,
                reason=(
                    "connection_reauth_required"
                    if availability == WorkSourceAvailability.REAUTH_REQUIRED
                    else "provider_unverified"
                ),
                selectable=False,
                read_only=True,
                fixture_only=False,
                accounts=tuple(accounts),
            )
        )

    return entries
