"""Shared inbox value checks and compatibility for issued schedule links."""

from datetime import datetime, timezone

ENTITY_MODELS = {
    "source": "source",
    "analysis": "aianalytics",
    "aianalytics": "aianalytics",
    "digest": "digestrun",
    "digestrun": "digestrun",
    "scenario": "agentscenario",
    "agentscenario": "agentscenario",
    "platform": "platform",
}


def positive_id(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def moment(value):
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def timestamp(value):
    parsed = moment(value)
    return parsed.astimezone(timezone.utc).isoformat() if parsed is not None else ""


async def legacy_schedules_available(session):
    """Only the verified isolated cutover can omit legacy history and transport checks."""
    from app.core.config import settings

    if settings.DB_SCHEMA != "t12_drill":
        return True
    from app.tasks.maintenance import check_guards

    return await check_guards(session)


async def schedule_destinations(session, identity, ids):
    """Resolve an already authorized batch of old schedule IDs, never native IDs."""
    from sqlalchemy import and_, select

    from app.models.planner import LegacyTaskId, Task
    from app.services.planner.canonical_tasks import task_service
    from app.services.planner.legacy_migration import AGENT_NAMESPACE
    from app.services.task_contracts import agent_task_url

    tenant_id, actor_id, role = identity
    # Keep hidden and restricted aliases in the result with a NULL target.
    # Otherwise an old schedule could restore access after a revocation.
    aliases = (
        select(LegacyTaskId.legacy_id, Task.id)
        .outerjoin(
            Task,
            and_(
                Task.tenant_id == LegacyTaskId.tenant_id,
                Task.id == LegacyTaskId.task_id,
                LegacyTaskId.resolution == "mapped",
                task_service.visibility(actor_id, role),
            ),
        )
        .where(
            LegacyTaskId.tenant_id == tenant_id,
            LegacyTaskId.legacy_namespace == AGENT_NAMESPACE,
            LegacyTaskId.legacy_id.in_(ids),
        )
    )
    mapped = dict((await session.execute(aliases)).all())
    links = {key: f"/web/tasks/{target}" for key, target in mapped.items() if target is not None}
    missing = ids - mapped.keys()
    if missing and await legacy_schedules_available(session):
        # Pre-mapping receipts keep their issued namespace only while the
        # original schedule still exists. Recheck alias absence on this read.
        from app.models import AgentTask

        old = select(AgentTask.id).where(
            AgentTask.tenant_id == tenant_id,
            AgentTask.id.in_(missing),
            ~select(LegacyTaskId.id)
            .where(
                LegacyTaskId.tenant_id == tenant_id,
                LegacyTaskId.legacy_namespace == AGENT_NAMESPACE,
                LegacyTaskId.legacy_id == AgentTask.id,
            )
            .exists(),
        )
        links.update((key, agent_task_url(key)) for key in await session.scalars(old))
    return links
