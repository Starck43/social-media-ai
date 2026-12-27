"""Read-only, actor-scoped choices for canonical task bindings.

A recommendation is not an execution token. Preview, publication and run
admission each reparse the plan and resolve the pin against current authority.
No network reads, credential decryption or automatic connection are required.
"""

import hashlib
import json
from dataclasses import asdict

from sqlalchemy import or_, select

from app.core.database import async_session_maker
from app.core.permissions import get_current_user, has_permission
from app.integrations.catalog import PROVIDERS
from app.integrations.catalog.task_capabilities import (
    Direction,
    PinKind,
    ResourceKind,
    TaskKind,
    selectable_social_capabilities,
    task_source_ports,
)
from app.integrations.task_resource_pins import (
    TelegramGrantPin,
    VKCredentialPin,
    WorkspaceAccountPin,
    WorkspaceConnectionPin,
)
from app.integrations.task_resources import ResourceSelection, ScopedResource, resolve_task_resource
from app.models import Platform, Source, WorkspaceConnection
from app.services.planner.canonical_tasks import task_service
from app.services.social.connector_authorizations import AuthorizationUnavailable
from app.services.social.telegram_grant_access import source_grant_selection
from app.services.social.vk_access import parse_vk_selection
from app.services.social.vk_connections import VKConnectionDenied, connection_catalog
from app.types import ActionType, SourceType

MAX_CHOICES = 100


def source_summary(name: str, source_type: SourceType | str | None) -> dict[str, str]:
    """Project an already authorized name and its localized type, never its search or grant metadata."""
    if not isinstance(source_type, SourceType):
        source_type = next((kind for kind in SourceType if kind.db_value == source_type), None)
    return {
        "name": name,
        "source_type": source_type.db_value if source_type is not None else "",
        "source_type_label": source_type.display_name if source_type is not None else "Источник",
    }


def _binding_pin(pin: VKCredentialPin | TelegramGrantPin | WorkspaceAccountPin) -> dict:
    """The compact VK preview rejects even a null credential_id in service mode."""
    if isinstance(pin, VKCredentialPin):
        return {"kind": pin.kind.value, "selection": pin.selection.to_dict()}
    return asdict(pin)


async def social_sources(session, identity, ids=None, *, limit=None):
    catalog = selectable_social_capabilities()
    providers = {entry.platform_type: (provider, key, entry) for provider, (key, entry) in catalog.items()}
    query = (
        select(Source, Platform.platform_type)
        .join(Platform)
        .where(
            Source.available_for_task_binding(identity[0]),
            or_(Source.owner_user_id == identity[1], Source.owner_user_id.is_(None)),
            Platform.is_active.is_(True),
            Platform.platform_type.in_(providers),
        )
        .order_by(Source.name, Source.id)
    )
    if ids is not None:
        query = query.where(Source.id.in_(ids))
    else:
        query = query.where(Source.in_directory())
    if limit is not None:
        query = query.limit(limit)
    rows = (await session.execute(query)).all()
    vk_pins = []
    if any(providers[platform][0] == "vk" for _, platform in rows):
        try:
            connections = await connection_catalog(tenant_id=identity[0], actor_id=identity[1], canonical_read=True)
        except VKConnectionDenied:
            connections = {}
        candidates = [
            item for item in connections.get("connections", []) if item["state"] in ("connected", "renewal_unverified")
        ]
        candidates.sort(key=lambda item: item["mode"] != "user")
        vk_pins = [VKCredentialPin(parse_vk_selection(item["selection"])) for item in candidates]
    options = []
    for source, platform_type in rows:
        provider, capability, entry = providers[platform_type]
        pins = vk_pins
        if entry.pin_kind == PinKind.ACCOUNT:
            connection_id = (source.params or {}).get("max_connection_id")
            if type(connection_id) is not int:
                continue
            row = await session.scalar(
                select(WorkspaceConnection).where(
                    *eligible_connection(identity[0], identity[1]),
                    WorkspaceConnection.id == connection_id,
                    WorkspaceConnection.provider_id == provider,
                )
            )
            if row is None:
                continue
            pins = [WorkspaceAccountPin.from_connection(row, source_id=source.id)]
        elif entry.pin_kind == PinKind.GRANT:
            try:
                grant = source_grant_selection(source)
                pins = [TelegramGrantPin(grant.grant_id, grant.authorization_revision)]
            except (AuthorizationUnavailable, ValueError):
                continue
        for pin in pins:
            result = await resolve_task_resource(
                session,
                tenant_id=identity[0],
                actor_id=identity[1],
                capability_id=capability,
                direction=Direction.READ,
                selection=ResourceSelection(entry.kind, source.id, credential_pin=pin),
                canonical_vk=True,
            )
            if isinstance(result, ScopedResource):
                options.append(
                    {
                        "id": source.id,
                        "external_id": source.external_id,
                        "query_anchor": source.source_type == SourceType.SEARCH,
                        **source_summary(source.name, source.source_type),
                        "platform": provider,
                        "platform_label": platform_type.display_name,
                        "capability": capability,
                        "pin": _binding_pin(pin),
                    }
                )
                break
    return options


def _paths(row, resource_kind):
    if resource_kind == ResourceKind.CRM:
        return (None,)
    if resource_kind == ResourceKind.MAIL_FOLDER:
        from app.integrations.email.imap_sync import get_imap_folders

        return get_imap_folders(row)
    if resource_kind == ResourceKind.DISK_FOLDER:
        policy = row.config.get("file_policy") if isinstance(row.config, dict) else None
        root = policy.get("root") if isinstance(policy, dict) else None
        # The resolver revalidates the full policy, including LIST restrictions.
        return (root,) if isinstance(root, str) and root else ()
    return ()


def eligible_connection(tenant_id, actor_id):
    """Common actor boundary for setup and correspondence reauthorization."""
    return (
        WorkspaceConnection.tenant_id == tenant_id,
        WorkspaceConnection.owner_user_id == actor_id,
        WorkspaceConnection.is_active.is_(True),
        WorkspaceConnection.state == "verified",
    )


def disk_choice_key(binding):
    """A stale selection must never follow a replacement account or a changed root."""
    return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()


async def disk_choices(session, identity):
    return await _connection_choices(session, identity, task_source_ports(TaskKind.DOCUMENTS))


async def _connection_choices(session, identity, ports):
    providers = {cap.provider for _, cap, _ in ports}
    if not providers:
        return [], False
    rows = list(
        await session.scalars(
            select(WorkspaceConnection)
            .where(
                *eligible_connection(identity[0], identity[1]),
                WorkspaceConnection.provider_id.in_(providers),
            )
            .order_by(WorkspaceConnection.id)
            .limit(MAX_CHOICES + 1)
        )
    )
    items = []
    for row in rows[:MAX_CHOICES]:
        for key, cap, operation in ports:
            if row.provider_id != cap.provider:
                continue
            pin = (
                WorkspaceConnectionPin if cap.pin_kind == PinKind.CONNECTION else WorkspaceAccountPin
            ).from_connection(row)
            for path in _paths(row, cap.kind):
                selection = ResourceSelection(cap.kind, row.id, path=path, credential_pin=pin)
                if not isinstance(
                    await resolve_task_resource(
                        session,
                        tenant_id=identity[0],
                        actor_id=identity[1],
                        capability_id=key,
                        direction=Direction.READ,
                        selection=selection,
                        canonical_vk=True,
                    ),
                    ScopedResource,
                ):
                    continue
                if len(items) >= MAX_CHOICES:
                    return items, True
                items.append(
                    {
                        "label": row.label or cap.provider,
                        "provider": cap.provider,
                        "resource_kind": cap.kind.value,
                        "operations": [operation],
                        "binding": {
                            "resource_id": row.id,
                            "capability": key,
                            "path": path,
                            "credential_pin": asdict(pin),
                        },
                    }
                )
                if cap.kind == ResourceKind.DISK_FOLDER:
                    item = items[-1]
                    item["disk_key"] = disk_choice_key(item["binding"])
                    provider = PROVIDERS[cap.provider].label
                    if item["label"] != provider:
                        provider = f"{provider} · {item['label']}"
                    item["disk_name"] = f"{provider} · {path}"
    return items, len(rows) > MAX_CHOICES


async def search_choice(session, identity):
    from app.services.web_research import web_research_service

    choice = public_search_choice(identity)
    if choice is not None and web_research_service.deployment is not None:
        preferred = await web_research_service.preferred_search(session, *identity[:2])
        if preferred == "exa":
            choice.update(label="Exa", parameters={"source": "exa"}, available=True, state="ready")
        else:
            choice.update(available=True, state="ready")
    return choice


def public_search_choice(identity):
    """Non-account discovery input, never a credential or execution authority."""
    from app.services.task_execution_plans import _permits
    from app.services.web_research import WebResearchRefusal, web_research_service

    if not _permits(identity, "source", ActionType.VIEW):
        return None
    try:
        web_research_service.task_search_provider()
        state = "ready"
    except WebResearchRefusal as exc:
        state = "unconfigured" if exc.code == "provider_unconfigured" else "disabled"
    return {
        "label": "Global Web Search",
        "operation": "web.search",
        "parameters": {"source": "global_web"},
        "available": state == "ready",
        "state": state,
    }


async def eligible_sources(task_kind: str):
    """Project explicit binding choices, not implicit account reads or provider readiness."""
    from app.integrations.bitrix24.crm_read import resolve_gate

    kind = TaskKind(task_kind)
    ports = task_source_ports(kind)
    async with async_session_maker() as session:
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        actor = get_current_user()
        if not has_permission(actor, "plannertask", ActionType.VIEW):
            raise PermissionError("task_view_denied")
        result = {"task_kind": kind.value, "capabilities": [], "sources": [], "truncated": False}
        if kind == TaskKind.WEB:
            choice = await search_choice(session, identity)
            if choice is None:
                raise PermissionError("source_view_denied")
            return {**result, "public_search": choice}
        if kind == TaskKind.WORK:
            from app.services.work_sources.inventory import (
                first_party_planner_choices,
                inventory_work_and_calendar_providers,
            )

            planner_choices = await first_party_planner_choices(session, tenant_id=identity[0], actor_id=identity[1])
            result["capabilities"].append(
                {
                    "provider": "planner",
                    "capability": "planner.calendar.read",
                    "operation": "planner.read_calendar",
                    "resource_kind": ResourceKind.PLANNER_CALENDAR.value,
                    "direction": Direction.READ.value,
                }
            )
            result["sources"].extend(planner_choices)
            can_view_sources = has_permission(actor, "source", ActionType.VIEW)
            if can_view_sources:
                for key, cap, operation in ports:
                    result["capabilities"].append(
                        {
                            "provider": cap.provider,
                            "capability": key,
                            "operation": operation,
                            "resource_kind": cap.kind.value,
                            "direction": cap.direction.value,
                        }
                    )
                if resolve_gate().permitted:
                    crm_ports = [(key, cap, op) for key, cap, op in ports if key == "bitrix24.external_tasks.list"]
                    if crm_ports:
                        ext_sources, truncated = await _connection_choices(session, identity, crm_ports)
                        result["sources"].extend(ext_sources)
                        result["truncated"] = truncated
            inventory = await inventory_work_and_calendar_providers(
                session,
                tenant_id=identity[0],
                actor_id=identity[1],
                include_external_connections=can_view_sources,
            )
            result["provider_inventory"] = [entry.to_dict() for entry in inventory]
            return result
        if not ports:
            # Manual tasks have no source. Web discovery remains a plan input,
            # never a fake account or a permission to perform live research.
            return result
        if not has_permission(actor, "source", ActionType.VIEW):
            raise PermissionError("source_view_denied")
        for key, cap, operation in ports:
            result["capabilities"].append(
                {
                    "provider": cap.provider,
                    "capability": key,
                    "operation": operation,
                    "resource_kind": cap.kind.value,
                    "direction": cap.direction.value,
                }
            )
        if kind == TaskKind.CRM and not resolve_gate().permitted:
            return result
        if kind == TaskKind.SOCIAL:
            rows = await social_sources(session, identity, limit=MAX_CHOICES + 1)
            for row in rows[:MAX_CHOICES]:
                operations = [op for key, _, op in ports if key == row["capability"]]
                if not operations:
                    continue
                result["sources"].append(
                    {
                        "label": row["name"],
                        "provider": row["platform"],
                        "resource_kind": ResourceKind.SOCIAL_SOURCE.value,
                        "operations": operations,
                        "binding": {
                            "resource_id": row["id"],
                            "capability": row["capability"],
                            "credential_pin": row["pin"],
                        },
                    }
                )
            result["truncated"] = len(rows) > MAX_CHOICES
        else:
            result["sources"], result["truncated"] = await _connection_choices(session, identity, ports)
        return result
