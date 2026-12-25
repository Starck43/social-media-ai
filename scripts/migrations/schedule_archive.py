"""Read pre-contraction dependencies only from the offline transfer and inspection tools."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.managers.job_manager import JobManager
from app.services.collection.source_deletion import SourceDeleteScopeError, schedule_source_scope, valid_source_row_id
from app.tasks.schedule_storage import ScheduleRetired, require_schedule_storage


async def schedule_model(session):
    await require_schedule_storage(session)
    from scripts.migrations.agent_task import AgentTask

    return AgentTask


async def history_schedule(session, tenant_id):
    JobManager._require_history_workspace(tenant_id)
    try:
        return await schedule_model(session)
    except ScheduleRetired:
        return None


def schedule_link_table(schedule):
    """Use the same association table for projected reads and locked ORM operations."""
    from scripts.migrations import schedule_schema as schema

    if getattr(schedule, "__table__", schedule) is not schema.issued_schedules:
        raise SourceDeleteScopeError()
    return schema.agent_task_sources


async def schedule_source_evidence(
    session: AsyncSession, schedule, tenant_id: int, task_id: int, *, locked_row=None
) -> list[int] | None:
    """Scope ordinary reads by join. A writer supplies its freshly locked row."""
    from sqlalchemy import inspect

    from app.models import SocialSource

    table = schedule_link_table(schedule)
    links = table.c
    issued = select(links.source_id).where(links.agent_task_id == task_id).order_by(links.source_id)
    if locked_row is None:
        issued = issued.join(schedule, schedule.id == links.agent_task_id).where(schedule.tenant_id == tenant_id)
    else:
        if (
            type(locked_row) is not schedule
            or locked_row not in session
            or not inspect(locked_row).persistent
            or inspect(locked_row).identity != (task_id,)
            or inspect(locked_row).attrs.tenant_id.history.has_changes()
            or locked_row.tenant_id != tenant_id
            or locked_row.id != task_id
        ):
            raise SourceDeleteScopeError()
        issued = issued.with_for_update(read=True, of=table)
    selected = issued.cte("selected_sources")
    # Lock the eligible rows before the outer join. PostgreSQL cannot lock its nullable side.
    eligible = (
        select(SocialSource.id)
        .join(selected, selected.c.source_id == SocialSource.id)
        .where(schedule_source_scope(tenant_id, task_id))
        .order_by(SocialSource.id)
    )
    if locked_row is not None:
        eligible = eligible.with_for_update(read=True, of=SocialSource)
    available = eligible.cte("available_sources")
    query = (
        select(selected.c.source_id, available.c.id)
        .outerjoin(available, available.c.id == selected.c.source_id)
        .order_by(selected.c.source_id)
    )
    ids = []
    for source_id, available_id in await session.execute(query):
        if available_id is None or not valid_source_row_id(source_id):
            return None
        ids.append(source_id)
    return ids
