"""Canonical local follow-up citing an authorized upstream work record (P22-T93).

Guarantees:
- Re-verifies active actor authority, connection pin, and upstream record existence before writing.
- Creates a strictly local private canonical Task (no recurrence / no local mirror schedule, no upstream clone).
- Links provenance through `SourceObject` + `TaskSourceLink(relation="work_source_followup")`.
- Replay-safe: repeated requests for the same `(tenant, actor, source_object)` reuse the existing follow-up task.
- Hidden/restricted upstream records and revoked credentials fail closed with zero DB side effects.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from app.core.permissions import get_current_user, has_permission
from app.integrations.task_resource_pins import WorkspaceConnectionPin
from app.models import SourceObject, Task, TaskSourceLink
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.types import ActionType

from .adapters import ExternalWorkReadAdapter
from .contracts import FollowUpResult

FOLLOWUP_LINK_RELATION = "work_source_followup"


async def _upsert_source_object(
    session: Any,
    *,
    tenant_id: int,
    connection_id: int,
    external_key: str,
) -> int:
    existing_id = await session.scalar(
        select(SourceObject.id).where(
            SourceObject.tenant_id == tenant_id,
            SourceObject.connection_id == connection_id,
            SourceObject.external_id == external_key,
        )
    )
    if existing_id is not None:
        return int(existing_id)

    row = SourceObject(
        tenant_id=tenant_id,
        connection_id=connection_id,
        external_id=external_key,
    )
    session.add(row)
    await session.flush()
    return int(row.id)


async def create_canonical_followup_from_work_record(
    session: Any,
    *,
    read_adapter: ExternalWorkReadAdapter,
    connection_id: int,
    external_id: str,
    title: str | None = None,
    description: str | None = None,
    credential_pin: WorkspaceConnectionPin | None = None,
) -> FollowUpResult:
    """Create (or replay-safely reuse) one canonical private follow-up citing an authorized upstream record."""
    if not has_permission(get_current_user(), "source", ActionType.VIEW):
        raise PermissionError("source_view_denied")

    tenant_id, actor_id, _ = await task_service.action_actor(session, ActionType.CREATE)

    # Re-authorize connection and re-read the exact upstream item before touching local storage.
    record = await read_adapter.get_record(
        session,
        tenant_id=tenant_id,
        actor_id=actor_id,
        connection_id=connection_id,
        external_id=external_id,
        credential_pin=credential_pin,
    )

    source_object_id = await _upsert_source_object(
        session,
        tenant_id=tenant_id,
        connection_id=connection_id,
        external_key=record.source_key,
    )

    existing_task_id = await session.scalar(
        select(Task.id)
        .join(TaskSourceLink, (TaskSourceLink.task_id == Task.id) & (TaskSourceLink.tenant_id == Task.tenant_id))
        .where(
            Task.tenant_id == tenant_id,
            Task.owner_user_id == actor_id,
            Task.deleted_at.is_(None),
            TaskSourceLink.source_object_id == source_object_id,
            TaskSourceLink.relation == FOLLOWUP_LINK_RELATION,
        )
        .limit(1)
    )

    provenance = {
        "provider_id": record.provider_id,
        "source_kind": record.source_kind,
        "connection_id": connection_id,
        "external_id": record.external_id,
        "source_key": record.source_key,
        "evidence": record.evidence,
        "read_only": True,
        "upstream_url": record.upstream_url,
    }

    if existing_task_id is not None:
        return FollowUpResult(
            task_id=int(existing_task_id),
            source_object_id=source_object_id,
            relation=FOLLOWUP_LINK_RELATION,
            source_key=record.source_key,
            provider_id=record.provider_id,
            created=False,
            provenance=provenance,
        )

    clean_title = (title or "").strip() or f"Follow-up: {record.title}"
    clean_title = clean_title[:240]
    clean_description = (description or "").strip()[:1000]

    # Strictly local private follow-up: never creates a recurring mirror schedule or upstream clone.
    task = await task_service.create(
        CreateTask(
            title=clean_title,
            description=clean_description,
            visibility="private",
        ),
        session=session,
    )
    link = TaskSourceLink(
        tenant_id=tenant_id,
        task_id=int(task.id),
        source_object_id=source_object_id,
        relation=FOLLOWUP_LINK_RELATION,
        details=provenance,
    )
    session.add(link)
    await session.flush()

    return FollowUpResult(
        task_id=int(task.id),
        source_object_id=source_object_id,
        relation=FOLLOWUP_LINK_RELATION,
        source_key=record.source_key,
        provider_id=record.provider_id,
        created=True,
        provenance=provenance,
    )


async def read_followup_provenance(session: Any, *, task_id: int) -> list[dict[str, Any]]:
    """Read tenant- and task-authorized provenance links for a canonical follow-up task."""
    tenant_id, _, _ = await task_service.action_actor(session, ActionType.VIEW)
    await task_service.get(task_id, session=session)

    rows = (
        await session.execute(
            select(
                TaskSourceLink.id,
                TaskSourceLink.relation,
                TaskSourceLink.details,
                SourceObject.connection_id,
                SourceObject.external_id,
            )
            .join(
                SourceObject,
                (SourceObject.id == TaskSourceLink.source_object_id)
                & (SourceObject.tenant_id == TaskSourceLink.tenant_id),
            )
            .where(
                TaskSourceLink.tenant_id == tenant_id,
                TaskSourceLink.task_id == task_id,
                TaskSourceLink.relation == FOLLOWUP_LINK_RELATION,
            )
            .order_by(TaskSourceLink.id)
        )
    ).all()

    return [
        {
            "link_id": int(link_id),
            "relation": relation,
            "connection_id": int(connection_id),
            "source_key": external_id,
            "details": dict(details or {}),
        }
        for link_id, relation, details, connection_id, external_id in rows
    ]
