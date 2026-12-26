"""Resolve a selection under current membership and provider policy without external I/O."""

from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import select

from app.core.config import settings
from app.integrations.catalog import CATALOG_VERSION, task_capabilities
from app.integrations.catalog.task_capabilities import Direction, PinKind, ResourceKind
from app.integrations.email.imap_sync import get_imap_folders
from app.integrations.file_workspace.policy import FileOperation
from app.integrations.task_resource_pins import (
    PIN_TYPES,
    CredentialPin,
    TelegramGrantPin,
    VKCredentialPin,
    WorkspaceAccountPin,
    WorkspaceConnectionPin,
    legacy_credential_pin,
)
from app.models import Platform, SocialSource, WorkspaceConnectionSecret
from app.models.managers.workspace_connection_manager import _authorize, _connection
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
        or (capability.method is not None and row.auth_method != capability.method)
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
) -> ScopedResource | ResolutionIssue:
    """Re-run at execution; owning handlers retain their checks and secret access."""
    try:
        await _authorize(session, tenant_id, actor_id, require_source_view=True)
        capability = task_capabilities.CAPABILITIES.get(capability_id)
        if capability is None or capability.handler is None:
            return ResolutionIssue.UNSUPPORTED
        if direction != capability.direction:
            return ResolutionIssue.READ_ONLY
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
        elif capability.kind == ResourceKind.CRM:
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
