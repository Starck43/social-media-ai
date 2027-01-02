"""Read-only, actor-scoped choices for canonical task bindings.

A recommendation is not an execution token. Preview, publication and run
admission each reparse the plan and resolve the pin against current authority.
OAuth mail scope checks stay inside the connector. Discovery never refreshes,
contacts a provider or projects credentials.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

from sqlalchemy import or_, select

from app.core.database import async_session_maker
from app.core.permissions import get_current_user, has_permission
from app.integrations.catalog import PROVIDERS
from app.integrations.catalog.task_capabilities import (
    Direction,
    OperationInputPort,
    OperationSpec,
    PinKind,
    ResourceKind,
    TaskKind,
    operation_ports,
    operation_spec,
    selectable_social_capabilities,
    task_operations,
    task_source_ports,
)
from app.integrations.task_resource_pins import (
    TelegramGrantPin,
    VKCredentialPin,
    WorkspaceAccountPin,
    WorkspaceConnectionPin,
    binding_identity,
)
from app.integrations.task_resources import ResourceSelection, ScopedResource, resolve_task_resource
from app.models import Platform, Source, WorkspaceConnection
from app.services.connections.visibility import connection_visible_clause, hidden_providers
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
    hidden = await hidden_providers(session, identity[1])
    catalog = selectable_social_capabilities()
    providers = {
        entry.platform_type: (provider, key, entry)
        for provider, (key, entry) in catalog.items()
        if provider not in hidden
    }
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
    hidden = await hidden_providers(session, identity[1])
    providers = {cap.provider for _, cap, _ in ports} - hidden
    if not providers:
        return [], False
    rows = list(
        await session.scalars(
            select(WorkspaceConnection)
            .where(
                *eligible_connection(identity[0], identity[1]),
                WorkspaceConnection.provider_id.in_(providers),
                connection_visible_clause(hidden),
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
            if cap.provider == "google_drive":
                from app.integrations.google_drive.connection import DriveError, task_grant

                try:
                    _, pin, drive = await task_grant(session, identity[0], identity[1], row.id)
                except (DriveError, PermissionError, ValueError):
                    continue
                paths = drive.keys()
            else:
                pin = (
                    WorkspaceConnectionPin if cap.pin_kind == PinKind.CONNECTION else WorkspaceAccountPin
                ).from_connection(row)
                paths = _paths(row, cap.kind)
            for path in paths:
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
                        operation=operation,
                    ),
                    ScopedResource,
                ):
                    continue
                if len(items) >= MAX_CHOICES:
                    return items, True
                binding = {
                    "resource_id": row.id,
                    "capability": key,
                    "path": path,
                    "credential_pin": asdict(pin),
                }
                items.append(
                    {
                        "label": row.label or cap.provider,
                        "provider": cap.provider,
                        "resource_kind": cap.kind.value,
                        "direction": cap.direction.value,
                        "operations": [operation],
                        "binding_id": binding_identity(binding),
                        "selected": False,
                        "readiness": "ready",
                        "binding": binding,
                    }
                )
                if cap.kind == ResourceKind.DISK_FOLDER:
                    item = items[-1]
                    item["disk_key"] = disk_choice_key(item["binding"])
                    provider = PROVIDERS[cap.provider].label
                    if item["label"] != provider:
                        provider = f"{provider} · {item['label']}"
                    display = path
                    if cap.provider == "google_drive":
                        folder = drive[path]
                        display = " / ".join(node["name"] for node in folder.get("path", ())) or folder.get("name")
                        if not display or sum(other.get("name") == folder.get("name") for other in drive.values()) > 1:
                            display = f"{display or 'Папка'} · {path[-8:]}"
                    item["disk_name"] = f"{provider} · {display}"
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


def _port_descriptor(port: OperationInputPort) -> dict[str, Any]:
    return {
        "name": port.name,
        "resource_kind": port.resource_kind.value,
        "direction": port.direction.value,
        "required": port.required,
    }


async def _has_reauth_connection(session, identity, providers: set[str]) -> bool:
    """Check whether the actor's own connection requires reconnection without revealing any account details."""
    hidden = await hidden_providers(session, identity[1])
    providers = providers - hidden
    if not providers:
        return False
    rows = list(
        await session.scalars(
            select(WorkspaceConnection)
            .where(
                WorkspaceConnection.tenant_id == identity[0],
                WorkspaceConnection.owner_user_id == identity[1],
                WorkspaceConnection.is_active.is_(True),
                WorkspaceConnection.state == "reauth",
                WorkspaceConnection.provider_id.in_(providers),
                connection_visible_clause(hidden),
            )
            .limit(1)
        )
    )
    return any(
        getattr(row, "tenant_id", None) == identity[0]
        and getattr(row, "owner_user_id", None) == identity[1]
        and getattr(row, "is_active", False)
        and getattr(row, "state", None) == "reauth"
        and getattr(row, "provider_id", None) in providers
        for row in rows
    )


def _operation_discovery_entry(
    spec: OperationSpec,
    *,
    sources: list[dict[str, Any]],
    destinations: list[dict[str, Any]],
    reauth_required: bool = False,
    unavailable: bool = False,
    connectionless_ready: bool = True,
) -> dict[str, Any]:
    """Build one operation's discovery summary. Discovery never marks a resource as selected."""
    available_kinds = {item.get("resource_kind") for item in sources}
    required_ports_covered = all(port.resource_kind.value in available_kinds for port in spec.required_inputs)
    if unavailable:
        readiness = "unavailable"
        next_action = "check_access"
        remedy: str | None = "Подключение этого типа сейчас недоступно."
    elif not spec.requires_connection and not spec.required_inputs:
        if connectionless_ready:
            readiness = "ready"
            next_action = "none"
            remedy = None
        else:
            readiness = "unavailable"
            next_action = "check_access"
            remedy = "Ресурс сейчас недоступен. Проверьте настройки."
    elif sources and required_ports_covered:
        readiness = "ready"
        next_action = "select_resource"
        remedy = "Выберите ресурс для этой операции."
    elif reauth_required:
        readiness = "reauth_required"
        next_action = "reconnect_account"
        remedy = "Требуется повторно подключить аккаунт."
    else:
        readiness = "missing_required_input"
        next_action = "connect_account"
        remedy = "Подключите подходящий аккаунт и выберите ресурс."
    return {
        "operation": spec.operation,
        "requires_connection": spec.requires_connection,
        "required_inputs": [_port_descriptor(port) for port in spec.required_inputs],
        "optional_inputs": [_port_descriptor(port) for port in spec.optional_inputs],
        "permitted_directions": [direction.value for direction in spec.permitted_directions],
        "sources": sources,
        "destinations": destinations,
        "selected": False,
        "readiness": readiness,
        "next_action": next_action,
        "remedy": remedy,
    }


def _summarize_operations(
    operations: list[dict[str, Any]], *, requires_connection: bool
) -> tuple[str, str, str | None]:
    if not operations:
        return ("ready", "none", None) if not requires_connection else ("unavailable", "check_access", None)
    if any(op["readiness"] == "ready" and op["next_action"] == "none" for op in operations):
        return "ready", "none", None
    if any(op["sources"] for op in operations):
        return "ready", "select_resource", "Выберите ресурс для этой операции."
    if any(op["readiness"] == "reauth_required" for op in operations):
        return "reauth_required", "reconnect_account", "Требуется повторно подключить аккаунт."
    if any(op["readiness"] == "unavailable" for op in operations):
        return "unavailable", "check_access", "Подключение этого типа сейчас недоступно."
    return "missing_required_input", "connect_account", "Подключите подходящий аккаунт и выберите ресурс."


async def eligible_operation_resources(
    operation: str,
    *,
    task_kind: str | None = None,
    direction: Direction = Direction.READ,
    operation_specs: Mapping[str, OperationSpec] | None = None,
) -> dict[str, Any]:
    """One server-side discovery answer for which resources a specific operation can use."""
    from app.integrations.bitrix24.crm_read import resolve_gate

    kind = TaskKind(task_kind) if task_kind is not None else None
    spec = operation_spec(operation, operation_specs=operation_specs)
    async with async_session_maker() as session:
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        actor = get_current_user()
        if not has_permission(actor, "plannertask", ActionType.VIEW):
            raise PermissionError("task_view_denied")
        if spec is None or (kind is not None and kind not in spec.task_kinds):
            return {
                "operation": operation,
                "direction": direction.value,
                "requires_connection": False,
                "required_inputs": [],
                "optional_inputs": [],
                "permitted_directions": [],
                "sources": [],
                "destinations": [],
                "selected": False,
                "readiness": "unsupported_operation",
                "next_action": "unsupported_operation",
                "remedy": "Операция не поддерживается.",
                "truncated": False,
            }
        if direction == Direction.WRITE and not spec.destinations:
            return {
                "operation": spec.operation,
                "direction": direction.value,
                "requires_connection": spec.requires_connection,
                "required_inputs": [_port_descriptor(port) for port in spec.required_inputs],
                "optional_inputs": [_port_descriptor(port) for port in spec.optional_inputs],
                "permitted_directions": [d.value for d in spec.permitted_directions],
                "sources": [],
                "destinations": [],
                "selected": False,
                "readiness": "read_only",
                "next_action": "read_only_operation",
                "remedy": "Операция поддерживает только чтение.",
                "truncated": False,
            }
        if spec.operation == "web.search":
            choice = await search_choice(session, identity)
            if choice is None:
                raise PermissionError("source_view_denied")
            entry = _operation_discovery_entry(
                spec,
                sources=[],
                destinations=[],
                connectionless_ready=bool(choice.get("available")),
            )
            return {**entry, "direction": direction.value, "public_search": choice, "truncated": False}
        if spec.operation == "planner.read_calendar":
            from app.services.work_sources.inventory import first_party_planner_choices

            planner_choices = await first_party_planner_choices(session, tenant_id=identity[0], actor_id=identity[1])
            entry = _operation_discovery_entry(
                spec, sources=planner_choices, destinations=[], connectionless_ready=True
            )
            return {**entry, "direction": direction.value, "truncated": False}
        if not has_permission(actor, "source", ActionType.VIEW):
            raise PermissionError("source_view_denied")
        declared = operation_ports(spec.operation, direction, task_kind=kind, operation_specs=operation_specs)
        social_ports = [(key, cap, port) for key, cap, port in declared if cap.kind == ResourceKind.SOCIAL_SOURCE]
        conn_ports = [(key, cap, port) for key, cap, port in declared if cap.kind != ResourceKind.SOCIAL_SOURCE]
        crm_permitted = resolve_gate().permitted
        if not crm_permitted:
            conn_ports = [(key, cap, port) for key, cap, port in conn_ports if cap.kind != ResourceKind.CRM]
        sources: list[dict[str, Any]] = []
        truncated = False
        if social_ports:
            allowed_keys = {key for key, _, _ in social_ports}
            rows = await social_sources(session, identity, limit=MAX_CHOICES + 1)
            for row in rows[:MAX_CHOICES]:
                if row["capability"] not in allowed_keys:
                    continue
                binding = {
                    "resource_id": row["id"],
                    "capability": row["capability"],
                    "credential_pin": row["pin"],
                }
                sources.append(
                    {
                        "label": row["name"],
                        "provider": row["platform"],
                        "resource_kind": ResourceKind.SOCIAL_SOURCE.value,
                        "direction": direction.value,
                        "operations": [spec.operation],
                        "binding_id": binding_identity(binding),
                        "selected": False,
                        "readiness": "ready",
                        "binding": binding,
                    }
                )
            truncated |= len(rows) > MAX_CHOICES
        if conn_ports:
            # Group declared connection ports by resource kind so CRM + disk operations stay distinct.
            query_ports = [(key, cap, port.capability_operation or spec.operation) for key, cap, port in conn_ports]
            conn_choices, conn_truncated = await _connection_choices(session, identity, query_ports)
            for choice in conn_choices:
                if spec.operation not in choice["operations"]:
                    choice["operations"] = [*choice["operations"], spec.operation]
            sources.extend(conn_choices)
            truncated |= conn_truncated
        gate_blocked = not crm_permitted and any(
            port.resource_kind == ResourceKind.CRM for port in spec.required_inputs
        )
        reauth_required = False
        if not sources and not gate_blocked and conn_ports:
            reauth_required = await _has_reauth_connection(
                session, identity, {cap.provider for _, cap, _ in conn_ports}
            )
        entry = _operation_discovery_entry(
            spec,
            sources=sources,
            destinations=[],
            reauth_required=reauth_required,
            unavailable=gate_blocked,
        )
        return {**entry, "direction": direction.value, "truncated": truncated}


async def eligible_sources(task_kind: str):
    """Project explicit binding choices, not implicit account reads or provider readiness."""
    from app.integrations.bitrix24.crm_read import resolve_gate

    kind = TaskKind(task_kind)
    ports = [
        (key, cap, spec.operation)
        for spec in task_operations(kind)
        for key, cap, _ in operation_ports(spec.operation, task_kind=kind)
    ]
    async with async_session_maker() as session:
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        actor = get_current_user()
        if not has_permission(actor, "plannertask", ActionType.VIEW):
            raise PermissionError("task_view_denied")
        result: dict[str, Any] = {
            "task_kind": kind.value,
            "capabilities": [],
            "sources": [],
            "destinations": [],
            "operations": [],
            "requires_connection": bool(ports),
            "readiness": "ready",
            "next_action": "none",
            "remedy": None,
            "truncated": False,
        }
        if kind == TaskKind.WEB:
            choice = await search_choice(session, identity)
            if choice is None:
                raise PermissionError("source_view_denied")
            web_spec = operation_spec("web.search")
            if web_spec is not None:
                op_entry = _operation_discovery_entry(
                    web_spec,
                    sources=[],
                    destinations=[],
                    connectionless_ready=bool(choice.get("available")),
                )
                result["operations"] = [op_entry]
                result["readiness"] = op_entry["readiness"]
                result["next_action"] = op_entry["next_action"]
                result["remedy"] = op_entry["remedy"]
            result["requires_connection"] = False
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
            crm_permitted = resolve_gate().permitted
            ext_sources: list[dict[str, Any]] = []
            if can_view_sources:
                hidden = await hidden_providers(session, identity[1])
                for key, cap, operation in ports:
                    if cap.provider in hidden:
                        continue
                    result["capabilities"].append(
                        {
                            "provider": cap.provider,
                            "capability": key,
                            "operation": operation,
                            "resource_kind": cap.kind.value,
                            "direction": cap.direction.value,
                        }
                    )
                if crm_permitted:
                    ext_sources, truncated = await _connection_choices(session, identity, ports)
                    result["sources"].extend(ext_sources)
                    result["truncated"] = truncated
            inventory = await inventory_work_and_calendar_providers(
                session,
                tenant_id=identity[0],
                actor_id=identity[1],
                include_external_connections=can_view_sources,
            )
            result["provider_inventory"] = [entry.to_dict() for entry in inventory]
            planner_spec = operation_spec("planner.read_calendar")
            if planner_spec is not None:
                result["operations"].append(
                    _operation_discovery_entry(
                        planner_spec,
                        sources=list(planner_choices),
                        destinations=[],
                        connectionless_ready=True,
                    )
                )
            crm_spec = operation_spec("crm.read")
            if can_view_sources and crm_spec is not None:
                reauth = False
                if crm_permitted and not ext_sources:
                    reauth = await _has_reauth_connection(session, identity, {"bitrix24"})
                result["operations"].append(
                    _operation_discovery_entry(
                        crm_spec,
                        sources=ext_sources,
                        destinations=[],
                        reauth_required=reauth,
                        unavailable=not crm_permitted,
                    )
                )
            result["requires_connection"] = False
            result["readiness"], result["next_action"], result["remedy"] = _summarize_operations(
                result["operations"], requires_connection=False
            )
            return result
        if not ports:
            # Manual tasks have no source. Web discovery remains a plan input,
            # never a fake account or a permission to perform live research.
            return result
        if not has_permission(actor, "source", ActionType.VIEW):
            raise PermissionError("source_view_denied")
        hidden = await hidden_providers(session, identity[1])
        for key, cap, operation in ports:
            if cap.provider in hidden:
                continue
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
            result["operations"] = [
                _operation_discovery_entry(spec, sources=[], destinations=[], unavailable=True)
                for spec in task_operations(kind)
            ]
            result["readiness"], result["next_action"], result["remedy"] = _summarize_operations(
                result["operations"], requires_connection=True
            )
            return result
        if kind == TaskKind.SOCIAL:
            rows = await social_sources(session, identity, limit=MAX_CHOICES + 1)
            for row in rows[:MAX_CHOICES]:
                operations = [op for key, _, op in ports if key == row["capability"]]
                if not operations:
                    continue
                binding = {
                    "resource_id": row["id"],
                    "capability": row["capability"],
                    "credential_pin": row["pin"],
                }
                result["sources"].append(
                    {
                        "label": row["name"],
                        "provider": row["platform"],
                        "resource_kind": ResourceKind.SOCIAL_SOURCE.value,
                        "direction": Direction.READ.value,
                        "operations": operations,
                        "binding_id": binding_identity(binding),
                        "selected": False,
                        "readiness": "ready",
                        "binding": binding,
                    }
                )
            result["truncated"] = len(rows) > MAX_CHOICES
            result["operations"] = [
                _operation_discovery_entry(
                    spec,
                    sources=[item for item in result["sources"] if spec.operation in item.get("operations", ())],
                    destinations=[],
                )
                for spec in task_operations(kind)
            ]
        else:
            result["sources"], result["truncated"] = await _connection_choices(session, identity, ports)
            providers = {cap.provider for _, cap, _ in ports}
            reauth_required = False
            if not result["sources"]:
                reauth_required = await _has_reauth_connection(session, identity, providers)
            result["operations"] = [
                _operation_discovery_entry(
                    spec,
                    sources=[item for item in result["sources"] if spec.operation in item.get("operations", ())],
                    destinations=[],
                    reauth_required=reauth_required,
                )
                for spec in task_operations(kind)
            ]
        result["readiness"], result["next_action"], result["remedy"] = _summarize_operations(
            result["operations"], requires_connection=True
        )
        return result
