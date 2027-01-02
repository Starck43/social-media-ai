"""Resolve a selection under current membership and provider policy without external I/O."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import select

from app.core.config import settings
from app.integrations.catalog import CATALOG_VERSION, PROVIDERS, task_capabilities
from app.integrations.catalog.task_capabilities import Direction, OperationSpec, PinKind, ResourceKind, TaskKind
from app.integrations.email.imap_sync import get_imap_folders, has_header_grant
from app.integrations.file_workspace.policy import FileOperation
from app.integrations.task_resource_pins import (
    PIN_TYPES,
    CredentialPin,
    TelegramGrantPin,
    VKCredentialPin,
    WorkspaceAccountPin,
    WorkspaceConnectionPin,
    binding_identity,
    legacy_credential_pin,
    parse_credential_pin,
    validate_binding_name,
)
from app.models import Platform, SocialSource, WorkspaceConnectionSecret
from app.models.managers.workspace_connection_manager import _authorize, _connection
from app.services.connections.visibility import provider_allowed
from app.services.file_workspace.yandex_reader import _stored_policy
from app.services.local_connector.runtime import get_gateway
from app.services.local_connector.wire import ConnectorUnavailable
from app.services.planner.tasks import planner_service
from app.services.social.connector_authorizations import AuthorizationUnavailable
from app.services.social.telegram_grant_access import _inspect_source_grant, source_grant_selection
from app.services.social.vk_access import VKSelection
from app.services.social.vk_connections import VKConnectionDenied, check_canonical_read_access, check_selected_access
from app.types import ActionType


@dataclass(frozen=True, init=False)
class ResourceSelection:
    kind: ResourceKind
    resource_id: int
    path: str | None
    credential_pin: CredentialPin | None

    def __init__(
        self,
        kind,
        resource_id,
        path=None,
        *,
        credential_pin=None,
        vk_access=None,
        telegram_grant=None,
        workspace_account=None,
    ):
        # Existing in-process consumers may still pass the former named pins.
        legacy = legacy_credential_pin(
            vk_access=vk_access, telegram_grant=telegram_grant, workspace_account=workspace_account
        )
        if legacy is not None and credential_pin is not None:
            raise ValueError("ambiguous_credential_pin")
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "resource_id", resource_id)
        object.__setattr__(self, "path", path)
        object.__setattr__(self, "credential_pin", credential_pin if credential_pin is not None else legacy)

    @property
    def vk_access(self) -> VKSelection | None:
        pin = self.credential_pin
        return pin.selection if isinstance(pin, VKCredentialPin) else None

    @property
    def telegram_grant(self) -> TelegramGrantPin | None:
        pin = self.credential_pin
        return pin if isinstance(pin, TelegramGrantPin) else None

    @property
    def workspace_account(self) -> WorkspaceAccountPin | None:
        pin = self.credential_pin
        return pin if isinstance(pin, WorkspaceAccountPin) else None


@dataclass(frozen=True)
class ScopedResource:
    tenant_id: int
    actor_id: int
    capability_id: str
    selection: ResourceSelection


class ResolutionIssue(StrEnum):
    UNSUPPORTED = "unsupported_capability"
    READ_ONLY = "read_only"
    SELECT_RESOURCE = "select_resource"
    UNAVAILABLE = "resource_unavailable"
    REAUTH = "reauth_required"
    INSTALLATION = "installation_required"


async def _social_issue(session, tenant_id, actor_id, capability, selection, *, canonical_vk, allow_expired_vk=False):
    if selection.path is not None:
        return ResolutionIssue.SELECT_RESOURCE
    if capability.platform_type is None:
        return ResolutionIssue.UNSUPPORTED
    source = await session.scalar(
        select(SocialSource)
        .join(Platform)
        .where(
            SocialSource.id == selection.resource_id,
            SocialSource.available_for_task_binding(tenant_id),
            Platform.platform_type == capability.platform_type,
            Platform.is_active.is_(True),
        )
        .execution_options(populate_existing=True)
    )
    if source is None:
        return ResolutionIssue.UNAVAILABLE
    pin = selection.credential_pin
    if isinstance(pin, VKCredentialPin):
        vk_access = pin.selection
        if source.params is not None and not isinstance(source.params, dict):
            return ResolutionIssue.UNAVAILABLE
        if source.owner_user_id not in (None, actor_id) or (source.params or {}).get("token_owner") not in (
            None,
            actor_id,
        ):
            return ResolutionIssue.UNAVAILABLE
        if vk_access.mode == "api" and any(not getattr(settings, key, None) for key in capability.installation_keys):
            return ResolutionIssue.INSTALLATION
        check_access = check_canonical_read_access if canonical_vk else check_selected_access
        from app.types import SourceType

        vk_method = "newsfeed.search" if getattr(source, "source_type", None) == SourceType.SEARCH else "wall.get"
        check_kwargs = {
            "tenant_id": tenant_id,
            "actor_id": actor_id,
            "required_methods": frozenset({vk_method}),
        }
        if canonical_vk and allow_expired_vk:
            check_kwargs["allow_expired"] = True
        decision = await check_access(vk_access, **check_kwargs)
        if not decision.allowed:
            if canonical_vk and decision.reason not in {
                "connection_expired",
                "connection_revoked",
                "connection_missing",
            }:
                return ResolutionIssue.UNAVAILABLE
            return ResolutionIssue.REAUTH if vk_access.mode == "user" else ResolutionIssue.UNAVAILABLE
    elif isinstance(pin, TelegramGrantPin):
        if not settings.TELEGRAM_ACCOUNT_RUNTIME_ENABLED:
            return ResolutionIssue.UNAVAILABLE
        grant = source_grant_selection(source)
        if grant.owner_user_id != actor_id:
            return ResolutionIssue.UNAVAILABLE
        if pin != TelegramGrantPin(grant.grant_id, grant.authorization_revision):
            return ResolutionIssue.REAUTH
        await _inspect_source_grant(session, grant)
    elif isinstance(pin, WorkspaceAccountPin):
        if pin.connection_id is None:
            return ResolutionIssue.SELECT_RESOURCE
        if source.owner_user_id != actor_id:
            return ResolutionIssue.UNAVAILABLE
        row = await _connection(session, tenant_id, actor_id, pin.connection_id)
        if capability.provider == "max":
            from app.services.social.max_collection import matches

            if not matches(source, row):
                return ResolutionIssue.UNAVAILABLE
        issue = _account_issue(row, capability, pin, source_id=source.id)
        if issue is not None:
            return issue
        return await _account_secret_issue(session, row)
    else:
        return ResolutionIssue.SELECT_RESOURCE
    return None


def _account_issue(row, capability, pin, *, source_id=None):
    if (
        row.provider_id != capability.provider
        or row.schema_version != CATALOG_VERSION
        or not capability.permits_method(row.auth_method)
        or not row.is_active
    ):
        return ResolutionIssue.UNAVAILABLE
    if pin != WorkspaceAccountPin.from_connection(row, source_id=source_id) or row.state == "reauth":
        return ResolutionIssue.REAUTH
    if row.state != "verified":
        return ResolutionIssue.UNAVAILABLE
    return None


async def _account_secret_issue(session, row):
    exists = await session.scalar(
        select(WorkspaceConnectionSecret.connection_id).where(
            WorkspaceConnectionSecret.connection_id == row.id,
            WorkspaceConnectionSecret.secret_encrypted != "",
        )
    )
    return ResolutionIssue.REAUTH if exists is None else None


def _available_ports(operation, direction, task_kind, operation_specs):
    ports = task_capabilities.operation_ports(
        operation, direction, task_kind=task_kind, operation_specs=operation_specs
    )
    if any(cap.kind == ResourceKind.CRM for _, cap, _ in ports):
        from app.integrations.bitrix24.crm_read import resolve_gate

        if not resolve_gate().permitted:
            return tuple(entry for entry in ports if entry[1].kind != ResourceKind.CRM)
    return ports


async def resolve_task_resource(
    session,
    *,
    tenant_id: int,
    actor_id: int,
    capability_id: str,
    direction: Direction,
    selection: ResourceSelection | None,
    canonical_vk: bool = False,
    allow_expired_vk: bool = False,
    operation: str | None = None,
    task_kind: TaskKind | None = None,
    operation_specs: Mapping[str, OperationSpec] | None = None,
) -> ScopedResource | ResolutionIssue:
    """Re-run at execution; owning handlers retain their checks and secret access."""
    try:
        await _authorize(session, tenant_id, actor_id, require_source_view=True)
        if operation is not None:
            spec = task_capabilities.operation_spec(operation, operation_specs=operation_specs)
            if spec is None or (task_kind is not None and task_kind not in spec.task_kinds):
                return ResolutionIssue.UNSUPPORTED
            if direction == Direction.WRITE and not spec.destinations:
                return ResolutionIssue.READ_ONLY
        capability = task_capabilities.CAPABILITIES.get(capability_id)
        if capability is None or capability.handler is None:
            return ResolutionIssue.UNSUPPORTED
        if direction != capability.direction:
            return ResolutionIssue.READ_ONLY
        if not await provider_allowed(session, actor_id, capability.provider):
            return ResolutionIssue.UNAVAILABLE
        if operation is not None:
            ports = _available_ports(operation, direction, task_kind, operation_specs)
            if not any(key == capability_id for key, _, _ in ports):
                return ResolutionIssue.UNAVAILABLE
        if (
            selection is None
            or (selection.path is not None and not isinstance(selection.path, str))
            or selection.kind != capability.kind
            or type(selection.resource_id) is not int
            or selection.resource_id <= 0
        ):
            return ResolutionIssue.SELECT_RESOURCE
        pin = selection.credential_pin
        if capability.pin_kind == PinKind.PATH_ONLY:
            if pin is not None:
                return ResolutionIssue.SELECT_RESOURCE
        elif not isinstance(pin, PIN_TYPES.get(capability.pin_kind, ())):
            return ResolutionIssue.SELECT_RESOURCE
        if capability.kind == ResourceKind.SOCIAL_SOURCE:
            issue = await _social_issue(
                session,
                tenant_id,
                actor_id,
                capability,
                selection,
                canonical_vk=canonical_vk,
                allow_expired_vk=allow_expired_vk,
            )
            if issue is not None:
                return issue
        elif capability.kind == ResourceKind.PAIRED_ROOT:
            if not selection.path:
                return ResolutionIssue.SELECT_RESOURCE
            if not settings.LOCAL_CONNECTOR_ENABLED or not settings.LOCAL_CONNECTOR_SECURITY_REVIEWED:
                return ResolutionIssue.UNAVAILABLE
            await get_gateway().store.authorize(
                owner_id=actor_id, device_id=selection.resource_id, roots=(selection.path,)
            )
        elif capability.provider == "google_drive":
            from app.integrations.google_drive.connection import DriveError, task_grant

            try:
                row, current, folders = await task_grant(session, tenant_id, actor_id, selection.resource_id)
            except DriveError as error:
                return ResolutionIssue.REAUTH if error.code == "oauth_reauth_required" else ResolutionIssue.UNAVAILABLE
            if selection.path not in folders or current != pin:
                return ResolutionIssue.UNAVAILABLE
            issue = await _account_secret_issue(session, row)
            if issue is not None:
                return issue
        elif capability.kind == ResourceKind.CRM:
            if capability.provider not in PROVIDERS:
                return ResolutionIssue.UNAVAILABLE
            if not isinstance(pin, WorkspaceConnectionPin) or selection.path is not None:
                return ResolutionIssue.SELECT_RESOURCE
            row = await _connection(session, tenant_id, actor_id, selection.resource_id)
            if (
                row.provider_id != capability.provider
                or row.schema_version != CATALOG_VERSION
                or (capability.method is not None and row.auth_method != capability.method)
                or not row.is_active
            ):
                return ResolutionIssue.UNAVAILABLE
            if pin != WorkspaceConnectionPin.from_connection(row) or row.state == "reauth":
                return ResolutionIssue.REAUTH
            if row.state != "verified":
                return ResolutionIssue.UNAVAILABLE
            issue = await _account_secret_issue(session, row)
            if issue is not None:
                return issue
        else:
            if capability.provider not in PROVIDERS:
                return ResolutionIssue.UNAVAILABLE
            if not isinstance(pin, WorkspaceAccountPin) or pin.connection_id is not None:
                return ResolutionIssue.SELECT_RESOURCE
            if capability.kind == ResourceKind.PORTAL:
                await planner_service._actor(session, ActionType.VIEW)
            row = await _connection(session, tenant_id, actor_id, selection.resource_id)
            issue = _account_issue(row, capability, pin)
            if issue is not None:
                return issue
            if capability.kind == ResourceKind.PORTAL:
                consent = row.config.get("task_source") if isinstance(row.config, dict) else None
                if (
                    selection.path is not None
                    or row.auth_method not in {"oauth2", "webhook_secret"}
                    or not isinstance(consent, dict)
                    or consent.get("read_consent") is not True
                    or consent.get("read_consented_by") != actor_id
                ):
                    return ResolutionIssue.UNAVAILABLE
            elif capability.kind == ResourceKind.MAIL_FOLDER:
                if selection.path not in get_imap_folders(row):
                    return ResolutionIssue.SELECT_RESOURCE
                if row.auth_method == "oauth2" and not await has_header_grant(session, row):
                    return ResolutionIssue.REAUTH
            elif capability.kind == ResourceKind.DISK_FOLDER:
                if row.platform != capability.provider:
                    return ResolutionIssue.UNAVAILABLE
                policy = _stored_policy(row.config)
                if selection.path is None:
                    return ResolutionIssue.SELECT_RESOURCE
                if not policy.permits(selection.path, FileOperation.LIST):
                    return ResolutionIssue.UNAVAILABLE
            issue = await _account_secret_issue(session, row)
            if issue is not None:
                return issue
        return ScopedResource(tenant_id, actor_id, capability_id, selection)
    except (AuthorizationUnavailable, VKConnectionDenied):
        return ResolutionIssue.REAUTH
    except (PermissionError, ConnectorUnavailable, ValueError):
        return ResolutionIssue.UNAVAILABLE


class SelectionStatus(StrEnum):
    READY = "ready"
    MISSING_REQUIRED_INPUT = "missing_required_input"
    REAUTH_REQUIRED = "reauth_required"
    UNSUPPORTED_OPERATION = "unsupported_operation"
    READ_ONLY = "read_only"
    UNAVAILABLE = "unavailable"


_SAFE_REMEDIES: dict[SelectionStatus, str | None] = {
    SelectionStatus.READY: None,
    SelectionStatus.MISSING_REQUIRED_INPUT: "Выберите ресурс для этой операции.",
    SelectionStatus.REAUTH_REQUIRED: "Требуется повторно подключить аккаунт.",
    SelectionStatus.UNSUPPORTED_OPERATION: "Операция не поддерживается.",
    SelectionStatus.READ_ONLY: "Операция поддерживает только чтение.",
    SelectionStatus.UNAVAILABLE: "Выбранный ресурс сейчас недоступен. Проверьте подключение и права доступа.",
}

_SAFE_NEXT_ACTIONS: dict[SelectionStatus, str] = {
    SelectionStatus.READY: "none",
    SelectionStatus.MISSING_REQUIRED_INPUT: "select_resource",
    SelectionStatus.REAUTH_REQUIRED: "reconnect_account",
    SelectionStatus.UNSUPPORTED_OPERATION: "unsupported_operation",
    SelectionStatus.READ_ONLY: "read_only_operation",
    SelectionStatus.UNAVAILABLE: "check_access",
}


@dataclass(frozen=True)
class ResourceSelectionCheck:
    """Server-side validation outcome for explicit or canonical resource bindings.

    Never reveals hidden account names, emails, paths, tenant IDs, or secrets.
    An unavailable/reauth/missing/unsupported choice never supplies a runnable binding.
    """

    operation: str
    direction: Direction
    status: SelectionStatus
    selected: bool
    runnable: bool
    binding_id: str | None = None
    resource: ScopedResource | None = None
    issue: ResolutionIssue | None = None
    next_action: str = "none"
    remedy: str | None = None
    binding_ids: tuple[str, ...] = ()
    resources: tuple[ScopedResource, ...] = ()
    failed_binding: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "direction": self.direction.value,
            "status": self.status.value,
            "selected": self.selected,
            "runnable": self.runnable,
            "binding_id": self.binding_id,
            "issue": self.issue.value if self.issue is not None else None,
            "next_action": self.next_action,
            "remedy": self.remedy,
        }


def _selection_result(
    operation: str,
    direction: Direction,
    status: SelectionStatus,
    *,
    selected: bool = False,
    runnable: bool = False,
    binding_id: str | None = None,
    resource: ScopedResource | None = None,
    issue: ResolutionIssue | None = None,
    binding_ids: tuple[str, ...] = (),
    resources: tuple[ScopedResource, ...] = (),
    failed_binding: Any = None,
) -> ResourceSelectionCheck:
    return ResourceSelectionCheck(
        operation=operation,
        direction=direction,
        status=status,
        selected=selected,
        runnable=runnable,
        binding_id=binding_id,
        resource=resource,
        issue=issue,
        next_action=_SAFE_NEXT_ACTIONS[status],
        remedy=_SAFE_REMEDIES[status],
        binding_ids=binding_ids,
        resources=resources,
        failed_binding=failed_binding,
    )


def _extract_canonical_binding(
    item: object, *, require_name: bool
) -> tuple[str | None, str, int, str | None, CredentialPin | None, str]:
    """Validate and extract canonical binding fields (including `name`) without mutating input."""
    resolved_binding_id = binding_identity(item)
    if isinstance(item, Mapping):
        name = item.get("name")
        if require_name or "name" in item:
            name = validate_binding_name(name)
        capability_id = item["capability"]
        resource_id = item["resource_id"]
        path = item.get("path")
        raw_pin = item.get("credential_pin")
    else:
        name = validate_binding_name(getattr(item, "name"))
        capability_id = getattr(item, "capability")
        resource_id = getattr(item, "resource_id")
        path = getattr(item, "path")
        raw_pin = getattr(item, "credential_pin")
    pin = parse_credential_pin(raw_pin)
    return name, capability_id, resource_id, path, pin, resolved_binding_id


async def _check_connectionless_operation(
    session, *, tenant_id: int, actor_id: int, operation: str, spec: OperationSpec
) -> ResolutionIssue | None:
    """Verify current authority and provider availability for connectionless operations."""
    require_source_view = operation == "web.search" or spec.requires_connection
    try:
        await _authorize(session, tenant_id, actor_id, require_source_view=require_source_view)
    except PermissionError:
        return ResolutionIssue.UNAVAILABLE
    if operation == "web.search":
        from app.services.web_research import WebResearchRefusal, web_research_service

        if web_research_service.deployment is None:
            try:
                web_research_service.task_search_provider()
            except WebResearchRefusal:
                return ResolutionIssue.UNAVAILABLE
    return None


ResourceResolver = Callable[..., Awaitable[ScopedResource | ResolutionIssue]]


async def validate_operation_selection(
    session,
    *,
    tenant_id: int,
    actor_id: int,
    operation: str,
    binding: Any = None,
    bindings: Sequence[Any] | None = None,
    direction: Direction = Direction.READ,
    task_kind: TaskKind | None = None,
    canonical_vk: bool = True,
    allow_expired_vk: bool = False,
    require_name: bool = False,
    operation_specs: Mapping[str, OperationSpec] | None = None,
    resolver: ResourceResolver | None = None,
) -> ResourceSelectionCheck:
    """Derive selected state and readiness for explicit or canonical binding(s).

    Enforces canonical binding shape (including `name`), current authority,
    provider availability, CRM release gate, and required vs optional port
    coverage (so an optional input can never satisfy a missing required input).
    """
    spec = task_capabilities.operation_spec(operation, operation_specs=operation_specs)
    if spec is None or (task_kind is not None and task_kind not in spec.task_kinds):
        return _selection_result(
            operation,
            direction,
            SelectionStatus.UNSUPPORTED_OPERATION,
            issue=ResolutionIssue.UNSUPPORTED,
        )
    if direction == Direction.WRITE and not spec.destinations:
        return _selection_result(
            operation,
            direction,
            SelectionStatus.READ_ONLY,
            issue=ResolutionIssue.READ_ONLY,
        )
    if binding is not None and bindings is not None:
        return _selection_result(
            operation,
            direction,
            SelectionStatus.UNAVAILABLE,
            issue=ResolutionIssue.UNAVAILABLE,
        )
    provided: list[Any]
    if bindings is not None:
        provided = list(bindings)
    elif binding is not None:
        provided = [binding]
    else:
        provided = []

    ports = spec.inputs if direction == Direction.READ else spec.destinations
    if not provided:
        if any(port.required for port in ports):
            return _selection_result(
                operation,
                direction,
                SelectionStatus.MISSING_REQUIRED_INPUT,
                issue=ResolutionIssue.SELECT_RESOURCE,
            )
        issue = await _check_connectionless_operation(
            session, tenant_id=tenant_id, actor_id=actor_id, operation=operation, spec=spec
        )
        if issue is not None:
            return _selection_result(operation, direction, SelectionStatus.UNAVAILABLE, issue=issue)
        return _selection_result(operation, direction, SelectionStatus.READY, selected=False, runnable=True)

    if not ports:
        return _selection_result(
            operation,
            direction,
            SelectionStatus.UNAVAILABLE,
            issue=ResolutionIssue.UNAVAILABLE,
            failed_binding=provided[0],
        )

    status_by_issue = {
        ResolutionIssue.REAUTH: SelectionStatus.REAUTH_REQUIRED,
        ResolutionIssue.SELECT_RESOURCE: SelectionStatus.MISSING_REQUIRED_INPUT,
        ResolutionIssue.READ_ONLY: SelectionStatus.READ_ONLY,
        ResolutionIssue.UNSUPPORTED: SelectionStatus.UNSUPPORTED_OPERATION,
        ResolutionIssue.UNAVAILABLE: SelectionStatus.UNAVAILABLE,
    }
    available = _available_ports(operation, direction, task_kind, operation_specs)
    resolve_fn = resolve_task_resource if resolver is None else resolver
    seen_names: set[str] = set()
    resolved_ids: list[str] = []
    resolved_resources: list[ScopedResource] = []
    satisfied_ports: set[str] = set()

    for item in provided:
        try:
            name, capability_id, resource_id, path, pin, resolved_binding_id = _extract_canonical_binding(
                item, require_name=require_name
            )
        except (ValueError, TypeError, KeyError):
            return _selection_result(
                operation,
                direction,
                SelectionStatus.UNAVAILABLE,
                issue=ResolutionIssue.UNAVAILABLE,
                failed_binding=item,
            )
        if name is not None:
            if name in seen_names:
                return _selection_result(
                    operation,
                    direction,
                    SelectionStatus.UNAVAILABLE,
                    issue=ResolutionIssue.UNAVAILABLE,
                    failed_binding=item,
                )
            seen_names.add(name)
        capability = task_capabilities.CAPABILITIES.get(capability_id)
        if capability is None or capability.handler is None:
            return _selection_result(
                operation,
                direction,
                SelectionStatus.UNSUPPORTED_OPERATION,
                issue=ResolutionIssue.UNSUPPORTED,
                failed_binding=item,
            )
        matching_ports = [port for key, _, port in available if key == capability_id]
        if not matching_ports:
            return _selection_result(
                operation,
                direction,
                SelectionStatus.UNAVAILABLE,
                issue=ResolutionIssue.UNAVAILABLE,
                failed_binding=item,
            )
        selection = ResourceSelection(capability.kind, resource_id, path=path, credential_pin=pin)
        outcome = await resolve_fn(
            session,
            tenant_id=tenant_id,
            actor_id=actor_id,
            capability_id=capability_id,
            direction=direction,
            selection=selection,
            canonical_vk=canonical_vk,
            allow_expired_vk=allow_expired_vk,
        )
        if not isinstance(outcome, ScopedResource):
            return _selection_result(
                operation,
                direction,
                status_by_issue.get(outcome, SelectionStatus.UNAVAILABLE),
                issue=outcome,
                failed_binding=item,
            )
        resolved_ids.append(resolved_binding_id)
        resolved_resources.append(outcome)
        for port in matching_ports:
            satisfied_ports.add(port.name)

    missing_required = [port for port in ports if port.required and port.name not in satisfied_ports]
    if missing_required:
        return _selection_result(
            operation,
            direction,
            SelectionStatus.MISSING_REQUIRED_INPUT,
            issue=ResolutionIssue.SELECT_RESOURCE,
            selected=False,
            runnable=False,
        )

    return _selection_result(
        operation,
        direction,
        SelectionStatus.READY,
        selected=True,
        runnable=True,
        binding_id=resolved_ids[0],
        resource=resolved_resources[0],
        issue=None,
        binding_ids=tuple(resolved_ids),
        resources=tuple(resolved_resources),
    )
