"""Resolve historical task aliases through canonical mappings and visibility."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.planner import LegacyTaskId, Task
from app.models.planner.legacy import AGENT_NAMESPACE, PLANNER_NAMESPACE

_NAMESPACES = frozenset({PLANNER_NAMESPACE, AGENT_NAMESPACE})


class LegacyIdentityError(ValueError):
    """A legacy key or mapping cannot be accepted safely."""


@dataclass(frozen=True)
class LegacyReference:
    tenant_id: int
    namespace: str
    legacy_id: int


def _validate_reference(tenant_id: int, namespace: str, legacy_id: int) -> LegacyReference:
    if type(tenant_id) is not int or not 0 < tenant_id < 2**31:
        raise LegacyIdentityError("invalid_workspace")
    if type(namespace) is not str or namespace not in _NAMESPACES:
        raise LegacyIdentityError("invalid_legacy_namespace")
    if type(legacy_id) is not int or not 0 < legacy_id < 2**63:
        raise LegacyIdentityError("invalid_legacy_id")
    return LegacyReference(tenant_id, namespace, legacy_id)


async def resolve_legacy_task(
    session: AsyncSession,
    *,
    tenant_id: int,
    namespace: str,
    legacy_id: int,
    lock: bool = False,
) -> Task | None:
    """Resolve an opaque legacy URL only through its scoped mapping."""

    reference = _validate_reference(tenant_id, namespace, legacy_id)
    query = (
        select(Task)
        .join(LegacyTaskId, LegacyTaskId.task_id == Task.id)
        .where(
            LegacyTaskId.tenant_id == reference.tenant_id,
            LegacyTaskId.legacy_namespace == reference.namespace,
            LegacyTaskId.legacy_id == reference.legacy_id,
            LegacyTaskId.readable_mapping(),
            Task.tenant_id == reference.tenant_id,
            Task.deleted_at.is_(None),
        )
        # Backfill uses this owner for attachment and visibility decisions.
        .execution_options(populate_existing=True)
    )
    return await session.scalar(query.with_for_update(of=LegacyTaskId) if lock else query)


async def project_legacy_task(tenant_id: int, namespace: str, legacy_id: int):
    """Resolve a legacy reference and apply canonical task visibility."""
    from app.core.database import async_session_maker
    from app.services.planner.canonical_tasks import task_service
    from app.services.planner.tasks import PlannerUnavailable

    async with async_session_maker() as session:
        try:
            task = await resolve_legacy_task(session, tenant_id=tenant_id, namespace=namespace, legacy_id=legacy_id)
        except LegacyIdentityError:
            raise PlannerUnavailable("planner_unavailable") from None
        if task is None:
            raise PlannerUnavailable("planner_unavailable")
        return await task_service.get(task.id, session=session)
