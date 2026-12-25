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


async def schedule_destinations(session, identity, ids):
    """Resolve an already authorized batch of old schedule IDs, never native IDs."""
    from sqlalchemy import and_, select

    from app.core.access_catalog import workspace_grants
    from app.core.permissions import get_current_user, has_permission
    from app.core.tenant_context import current_tenant_id, is_bypass
    from app.models.managers.job_manager import JobManager, valid_job_key
    from app.models.managers.tenant_manager import tenant_users
    from app.models.planner import LegacyTaskId, Task
    from app.models.planner.legacy import AGENT_NAMESPACE
    from app.services.planner.canonical_tasks import task_service
    from app.services.task_contracts import agent_task_url
    from app.types import ActionType

    tenant_id, actor_id, role = identity
    actor = get_current_user()
    ids = {key for key in ids if valid_job_key(key)}
    if (
        not ids
        or is_bypass()
        or not valid_job_key(tenant_id)
        or not valid_job_key(actor_id)
        or current_tenant_id() != tenant_id
        or getattr(actor, "id", None) != actor_id
        or ("agenttask", ActionType.VIEW) not in workspace_grants(role)
        or not has_permission(actor, "agenttask", ActionType.VIEW)
        or not task_service.action_allowed(identity, ActionType.VIEW)
    ):
        return {}
    roles = await tenant_users.current_web_roles(session)
    if roles is None or roles.workspace != role:
        return {}
    # Keep hidden and restricted aliases in the result with a NULL target.
    # Otherwise an old schedule could restore access after a revocation.
    aliases = (
        select(LegacyTaskId.legacy_id, Task.id)
        .outerjoin(
            Task,
            and_(
                Task.tenant_id == LegacyTaskId.tenant_id,
                Task.id == LegacyTaskId.task_id,
                LegacyTaskId.readable_mapping(),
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
    if missing:
        original = await JobManager.unmapped_schedule_ids(session, tenant_id, missing)
        links.update((key, agent_task_url(key)) for key in original)
    return links
