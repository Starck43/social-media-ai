"""Connector gate for the `crm` scenario task type (P22-T75)."""

from app.types.enums.analysis_types import ScenarioTaskType

# Providers that make the `crm` task type creatable. Extend here, never with a per-brand branch in the UI.
CRM_PROVIDERS: frozenset[str] = frozenset({"bitrix24"})


def creatable_task_types(connected_provider_ids) -> tuple[str, ...]:
    """Scenario task types offered in creation; `crm` needs at least one usable CRM connection."""
    has_crm = any(str(p or "").strip().lower() in CRM_PROVIDERS for p in connected_provider_ids or ())
    return tuple(v for v in ScenarioTaskType.values() if v != ScenarioTaskType.CRM.value or has_crm)


async def connected_provider_ids(tenant_id: int | None, actor_id: int | None) -> list[str]:
    """Provider ids of the actor's active, verified workspace connections (fail closed on missing identity)."""
    if type(tenant_id) is not int or type(actor_id) is not int:
        return []
    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.models.integrations.connection import WorkspaceConnection
    from app.services.connections.visibility import hidden_providers

    async with async_session_maker() as session:
        visible = CRM_PROVIDERS - await hidden_providers(session, actor_id)
        rows = await session.execute(
            select(WorkspaceConnection.provider_id).where(
                WorkspaceConnection.tenant_id == tenant_id,
                WorkspaceConnection.owner_user_id == actor_id,
                WorkspaceConnection.is_active.is_(True),
                WorkspaceConnection.state == "verified",
                WorkspaceConnection.provider_id.in_(sorted(visible)),
            )
        )
        return [row[0] for row in rows]


CRM_CONNECTOR_REQUIRED = "Тип «CRM и клиенты» доступен только при подключённой и проверенной CRM (Битрикс24)"


def ensure_task_type_creatable(task_type: str | None, allowed: tuple[str, ...] | None) -> None:
    """Raise ValueError when `task_type` is `crm` but the connector gate (`allowed`) does not offer it."""
    if allowed is not None and str(task_type or "").strip().lower() == ScenarioTaskType.CRM.value:
        if ScenarioTaskType.CRM.value not in allowed:
            raise ValueError(CRM_CONNECTOR_REQUIRED)


async def creatable_for_current_actor() -> tuple[str, ...]:
    """`creatable_task_types` for the request-scoped acting user (tenant and user context vars)."""
    from app.core.permissions import get_current_user
    from app.core.tenant_context import current_tenant_id

    user = get_current_user()
    return creatable_task_types(await connected_provider_ids(current_tenant_id(), getattr(user, "id", None)))
