"""Pre-retirement task and source-link transactions, for historical fixtures only."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping, Sequence

from app.core.permissions import require_permission
from app.types import ActionType

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.scheduling.agent_task import AgentTask


@require_permission("agenttask", ActionType.CREATE)
async def create_legacy_schedule(*, session: "AsyncSession | None" = None, **values: Any) -> "AgentTask":
    """Seed an intact historical schedule with its original checks and transaction boundaries."""
    from app.models.managers.agent_task_manager import AgentTaskManager
    from app.tasks.schedule_storage import require_schedule_storage

    manager = AgentTaskManager()
    manager._validate_create_fields(values)
    async with manager._get_owned_session(session) as db:
        await require_schedule_storage(db)
        stamped = await manager._apply_tenant(db, dict(values))
        await manager._validate_scenario_binding(db, stamped["tenant_id"], stamped.get("agent_scenario_id"))
        return await manager._create_row(session=db, **stamped)


def _current_owner_id() -> int | None:
    """Return the authenticated creator for ordinary task entry points."""
    from app.core.permissions import get_current_user

    actor_id = getattr(get_current_user(), "id", None)
    return actor_id if type(actor_id) is int and actor_id > 0 else None


async def persist_task_create(
    session: "AsyncSession",
    *,
    task_values: Mapping[str, Any],
    source_ids: Sequence[int] | None = None,
    tenant_id: int | None = None,
    canonical_owner_id: int | None = None,
    attach_to_task_id: int | None = None,
) -> "AgentTask":
    """Persist one task and its optional source links in the caller's UoW.

    The caller must already own an active transaction and the permissions needed
    for each manager call. Keeping the session explicit makes a failed link
    write roll back the task row as well. The optional tenant id must match the
    task tenant resolved by BaseManager, including its bypass/default path.
    """
    if not session.in_transaction():
        raise RuntimeError("Task creation requires an active transaction")

    from app.models.managers.agent_task_manager import AgentTaskManager
    from tests.shared.legacy_source_links import LegacySourceLinks

    manager = AgentTaskManager()
    stamped = await manager._apply_tenant(session, dict(task_values))
    resolved_tenant_id = stamped.get("tenant_id")
    if tenant_id is not None and tenant_id != resolved_tenant_id:
        raise ValueError("Task workspace changed during creation")
    if resolved_tenant_id is not None:
        from app.models.managers.job_manager import JobManager

        await JobManager.lock_source_admission(session, resolved_tenant_id)
    elif source_ids is not None:
        raise ValueError("Task source writes require an explicit workspace")

    task = await create_legacy_schedule(session=session, **stamped)
    if source_ids is not None:
        await LegacySourceLinks().set_sources(task.id, list(source_ids), session=session)
    owner_user_id = canonical_owner_id if canonical_owner_id is not None else _current_owner_id()
    if owner_user_id is not None:
        from app.services.planner.legacy_migration import compatibility_writer

        await compatibility_writer.agent(
            session,
            task,
            owner_user_id=owner_user_id,
            attach_to_task_id=attach_to_task_id,
        )
    return task


async def create_task_with_sources(
    *,
    task_values: Mapping[str, Any],
    source_ids: Sequence[int] | None,
    tenant_id: int | None,
    canonical_owner_id: int | None = None,
) -> "AgentTask":
    """Own the transaction for task creation and its optional source links.

    Adapters with distinct create/link permission scopes use the explicit-session
    `persist_task_create` primitive inside their existing transaction instead.
    """
    from app.core.database import new_session

    session = new_session()
    try:
        async with session.begin():
            return await persist_task_create(
                session,
                task_values=task_values,
                source_ids=source_ids,
                tenant_id=tenant_id,
                canonical_owner_id=canonical_owner_id,
            )
    finally:
        await session.close()
