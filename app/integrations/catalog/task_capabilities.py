"""Task operation catalog. Provider setup descriptors do not authorize operations."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from app.types import PlatformType


class Direction(StrEnum):
    READ = "read"
    WRITE = "write"


class TaskKind(StrEnum):
    """What the person wants to do, distinct from a scenario or connector type."""

    MANUAL = "manual"
    SOCIAL = "social"
    MAIL = "mail"
    DOCUMENTS = "documents"
    CRM = "crm"
    WEB = "web"
    WORK = "work"


@dataclass(frozen=True)
class TaskPort:
    kind: TaskKind
    operation: str


_SOCIAL = (TaskPort(TaskKind.SOCIAL, "social.collect"), TaskPort(TaskKind.SOCIAL, "social.cached"))
_MAIL = (TaskPort(TaskKind.MAIL, "mail.read_headers"),)
_DISK = (TaskPort(TaskKind.DOCUMENTS, "disk.list_folder"),)
_CRM = (TaskPort(TaskKind.CRM, "crm.read"),)
_CRM_WORK = (TaskPort(TaskKind.CRM, "crm.read"), TaskPort(TaskKind.WORK, "crm.read"))


class ResourceKind(StrEnum):
    MAIL_FOLDER = "mail_folder"
    DISK_FOLDER = "disk_folder"
    PORTAL = "portal"
    PAIRED_ROOT = "paired_root"
    SOCIAL_SOURCE = "social_source"
    CRM = "crm"
    PLANNER_CALENDAR = "planner_calendar"
    EXTERNAL_WORK = "external_work"


class PinKind(StrEnum):
    VK_CREDENTIAL = "vk_credential"
    GRANT = "grant"
    ACCOUNT = "account"
    PATH_ONLY = "path_only"
    CONNECTION = "connection"


@dataclass(frozen=True)
class Capability:
    provider: str
    kind: ResourceKind
    handler: str | None
    method: str | None = None
    installation_keys: tuple[str, ...] = ()
    direction: Direction = Direction.READ
    pin_kind: PinKind = PinKind.ACCOUNT
    platform_type: PlatformType | None = None
    dynamic_social_scope: bool = False
    capability: str | None = None
    # Opt in per operation. Setup, a handler, or a matching resource kind
    # alone never make a connector a source for an execution plan.
    task_ports: tuple[TaskPort, ...] = ()

    alternate_methods: tuple[str, ...] = ()

    def permits_method(self, method: str) -> bool:
        return self.method is None or method == self.method or method in self.alternate_methods

    def supports(
        self, operation: str, resource_kind: ResourceKind, direction: Direction, *, task_kind: TaskKind | None = None
    ) -> bool:
        return bool(
            self.handler
            and self.kind == resource_kind
            and self.direction == direction
            and any(
                port.operation == operation and (task_kind is None or port.kind == task_kind)
                for port in self.task_ports
            )
        )


def _crm_read(*, task_ports: tuple[TaskPort, ...] = _CRM) -> Capability:
    """CRM read over a verified connection (`crm_read` runtime handler; fail-closed gate enforces release)."""
    return Capability("bitrix24", ResourceKind.CRM, "crm_read", pin_kind=PinKind.CONNECTION, task_ports=task_ports)


CAPABILITIES = MappingProxyType(
    {
        "bitrix24.contacts.list": _crm_read(),
        "bitrix24.contacts.search": _crm_read(),
        "bitrix24.contacts.get": _crm_read(),
        "bitrix24.deals.list": _crm_read(),
        "bitrix24.deals.get": _crm_read(),
        "bitrix24.external_tasks.list": _crm_read(task_ports=_CRM_WORK),
        "bitrix24.external_tasks.get": _crm_read(task_ports=_CRM_WORK),
        # No runtime handler or product entitlement. Only the command registry owns the
        # default-off release and KILL_EXTERNAL_TASK_TRANSITION switch; never a read grant.
        "external_task.transition.v1": Capability(
            "bitrix24", ResourceKind.CRM, None, direction=Direction.WRITE, pin_kind=PinKind.CONNECTION
        ),
        "mailru_mail.headers.read": Capability(
            "mailru_mail", ResourceKind.MAIL_FOLDER, "imap_sync", "app_password", task_ports=_MAIL
        ),
        "yandex_mail.headers.read": Capability(
            "yandex_mail",
            ResourceKind.MAIL_FOLDER,
            "imap_sync",
            "app_password",
            task_ports=_MAIL,
            alternate_methods=("oauth2",),
        ),
        "gmail.headers.read": Capability(
            "gmail", ResourceKind.MAIL_FOLDER, "imap_sync", "app_password", task_ports=_MAIL
        ),
        "custom_mail.headers.read": Capability(
            "custom_mail", ResourceKind.MAIL_FOLDER, "imap_sync", "app_password", task_ports=_MAIL
        ),
        "yandex_disk.folders.list": Capability(
            "yandex_disk", ResourceKind.DISK_FOLDER, "list_owned_folder", "oauth_token", task_ports=_DISK
        ),
        "google_drive.folders.list": Capability(
            "google_drive", ResourceKind.DISK_FOLDER, "list_owned_folder", "oauth2", task_ports=_DISK
        ),
        "mailru_cloud.folders.list": Capability(
            "mailru_cloud", ResourceKind.DISK_FOLDER, "list_owned_folder", "webdav_password", task_ports=_DISK
        ),
        "local_gateway.search": Capability(
            "local_gateway", ResourceKind.PAIRED_ROOT, "connector_gateway", pin_kind=PinKind.PATH_ONLY
        ),
        "vk.posts.read": Capability(
            "vk",
            ResourceKind.SOCIAL_SOURCE,
            "social_collection",
            installation_keys=("VK_SERVICE_KEY",),
            pin_kind=PinKind.VK_CREDENTIAL,
            task_ports=_SOCIAL,
            platform_type=PlatformType.VK,
            dynamic_social_scope=True,
            capability="connector.vk.read",
        ),
        "vk.posts.search": Capability(
            "vk",
            ResourceKind.SOCIAL_SOURCE,
            "social_collection",
            installation_keys=("VK_SERVICE_KEY",),
            pin_kind=PinKind.VK_CREDENTIAL,
            task_ports=_SOCIAL,
            platform_type=PlatformType.VK,
            dynamic_social_scope=False,
            capability="connector.vk.search",
        ),
        "max.posts.read": Capability(
            "max",
            ResourceKind.SOCIAL_SOURCE,
            "social_collection",
            "bot_token",
            pin_kind=PinKind.ACCOUNT,
            task_ports=_SOCIAL,
            platform_type=PlatformType.MAX,
            capability="connector.max.read",
        ),
        "telegram.session.read": Capability(
            "telegram",
            ResourceKind.SOCIAL_SOURCE,
            "social_collection",
            "session",
            pin_kind=PinKind.GRANT,
            task_ports=_SOCIAL,
            platform_type=PlatformType.TELEGRAM,
            dynamic_social_scope=True,
            capability="connector.telegram.read",
        ),
        "telegram.bot.read": Capability(
            "telegram",
            ResourceKind.SOCIAL_SOURCE,
            None,
            installation_keys=("TELEGRAM_BOT_TOKEN",),
            capability="connector.telegram.read",
        ),
    }
)

PRODUCT_CAPABILITIES: frozenset[str] = frozenset(
    cap.capability for cap in CAPABILITIES.values() if cap.capability is not None
)


def declared_product_capability(platform: str, operation: str = "read") -> str | None:
    """Resolve the catalog-declared product right for a platform operation."""
    norm_platform = (platform or "").strip().lower()
    norm_operation = (operation or "read").strip().lower()
    suffix = f".{norm_operation}"
    for key, entry in CAPABILITIES.items():
        if entry.capability is None:
            continue
        entry_platform = entry.platform_type.db_value if entry.platform_type is not None else entry.provider
        if entry_platform == norm_platform and key.endswith(suffix):
            return entry.capability
    return None


def connector_product_capabilities(platform: str) -> tuple[str, ...]:
    """Return all catalog-declared product rights required by a connector platform."""
    norm_platform = (platform or "").strip().lower()
    seen: list[str] = []
    for entry in CAPABILITIES.values():
        if entry.capability is None:
            continue
        entry_platform = entry.platform_type.db_value if entry.platform_type is not None else entry.provider
        if (entry.provider == norm_platform or entry_platform == norm_platform) and entry.capability not in seen:
            seen.append(entry.capability)
    return tuple(seen)


def _configured(capability: Capability) -> bool:
    # Keep Drive's personal OAuth adapter out of generic setups and non-Drive deployments.
    # Its declaration remains available to decode existing plans after configuration loss.
    if capability.provider == "google_drive":
        from app.integrations.google_drive.connection import google_drive_configured

        return google_drive_configured()
    return True


def task_source_ports(kind: TaskKind, direction: Direction = Direction.READ):
    """Connector declarations retained for reading existing plans. Use operation_ports for executable choices."""
    return tuple(
        (key, capability, port.operation)
        for key, capability in CAPABILITIES.items()
        for port in capability.task_ports
        if port.kind == kind
        and _configured(capability)
        and capability.supports(port.operation, capability.kind, direction, task_kind=kind)
    )


def dynamic_social_capabilities():
    """Capabilities supported by the legacy all-authorized social plan."""
    return {
        capability.provider: (capability_id, capability)
        for capability_id, capability in CAPABILITIES.items()
        if capability.dynamic_social_scope
        and capability.pin_kind in {PinKind.VK_CREDENTIAL, PinKind.GRANT}
        and capability.kind == ResourceKind.SOCIAL_SOURCE
        and capability.platform_type is not None
        and capability.supports("social.collect", ResourceKind.SOCIAL_SOURCE, Direction.READ, task_kind=TaskKind.SOCIAL)
    }


def selectable_social_capabilities():
    """MAX requires an explicit, verified chat. Never expand an all-authorized plan to MAX."""
    return {**dynamic_social_capabilities(), "max": ("max.posts.read", CAPABILITIES["max.posts.read"])}


@dataclass(frozen=True)
class OperationInputPort:
    """Explicit input or destination resource slot declared by one operation."""

    name: str
    resource_kind: ResourceKind
    direction: Direction = Direction.READ
    required: bool = True
    # Only used when an operation explicitly declares a secondary port backed by
    # another capability operation (e.g. a deal review declaring a separate disk folder).
    capability_operation: str | None = None


@dataclass(frozen=True)
class OperationSpec:
    """Operation-level resource contract: required inputs, permitted directions, and destinations."""

    operation: str
    task_kinds: tuple[TaskKind, ...]
    inputs: tuple[OperationInputPort, ...] = ()
    destinations: tuple[OperationInputPort, ...] = ()
    requires_connection: bool = True
    permitted_directions: tuple[Direction, ...] = (Direction.READ,)

    @property
    def required_inputs(self) -> tuple[OperationInputPort, ...]:
        return tuple(port for port in self.inputs if port.required)

    @property
    def optional_inputs(self) -> tuple[OperationInputPort, ...]:
        return tuple(port for port in self.inputs if not port.required)


# Canonical per-operation resource declarations. Keep CRM, disk, mail, and social
# strictly separate; no operation has a supported write destination port yet.
OPERATION_SPECS: Mapping[str, OperationSpec] = MappingProxyType(
    {
        "social.collect": OperationSpec(
            operation="social.collect",
            task_kinds=(TaskKind.SOCIAL,),
            inputs=(OperationInputPort("source", ResourceKind.SOCIAL_SOURCE, Direction.READ, required=True),),
            destinations=(),
            requires_connection=True,
            permitted_directions=(Direction.READ,),
        ),
        "social.cached": OperationSpec(
            operation="social.cached",
            task_kinds=(TaskKind.SOCIAL,),
            inputs=(OperationInputPort("source", ResourceKind.SOCIAL_SOURCE, Direction.READ, required=True),),
            destinations=(),
            requires_connection=True,
            permitted_directions=(Direction.READ,),
        ),
        "mail.read_headers": OperationSpec(
            operation="mail.read_headers",
            task_kinds=(TaskKind.MAIL,),
            inputs=(OperationInputPort("mail_folder", ResourceKind.MAIL_FOLDER, Direction.READ, required=True),),
            destinations=(),
            requires_connection=True,
            permitted_directions=(Direction.READ,),
        ),
        "disk.list_folder": OperationSpec(
            operation="disk.list_folder",
            task_kinds=(TaskKind.DOCUMENTS,),
            inputs=(OperationInputPort("disk_folder", ResourceKind.DISK_FOLDER, Direction.READ, required=True),),
            destinations=(),
            requires_connection=True,
            permitted_directions=(Direction.READ,),
        ),
        "crm.read": OperationSpec(
            operation="crm.read",
            task_kinds=(TaskKind.CRM, TaskKind.WORK),
            inputs=(OperationInputPort("crm_connection", ResourceKind.CRM, Direction.READ, required=True),),
            destinations=(),
            requires_connection=True,
            permitted_directions=(Direction.READ,),
        ),
        "web.search": OperationSpec(
            operation="web.search",
            task_kinds=(TaskKind.WEB,),
            inputs=(),
            destinations=(),
            requires_connection=False,
            permitted_directions=(Direction.READ,),
        ),
        "planner.read_calendar": OperationSpec(
            operation="planner.read_calendar",
            task_kinds=(TaskKind.WORK,),
            inputs=(),
            destinations=(),
            requires_connection=False,
            permitted_directions=(Direction.READ,),
        ),
    }
)


def operation_spec(
    operation: str,
    *,
    operation_specs: Mapping[str, OperationSpec] | None = None,
) -> OperationSpec | None:
    specs = OPERATION_SPECS if operation_specs is None else operation_specs
    return specs.get(operation)


def task_operations(
    kind: TaskKind,
    *,
    operation_specs: Mapping[str, OperationSpec] | None = None,
) -> tuple[OperationSpec, ...]:
    specs = OPERATION_SPECS if operation_specs is None else operation_specs
    return tuple(spec for spec in specs.values() if kind in spec.task_kinds)


def operation_ports(
    operation: str,
    direction: Direction = Direction.READ,
    *,
    task_kind: TaskKind | None = None,
    capabilities: Mapping[str, Capability] | None = None,
    operation_specs: Mapping[str, OperationSpec] | None = None,
) -> tuple[tuple[str, Capability, OperationInputPort], ...]:
    """Return declared `(capability_id, capability, port)` entries for one operation and direction."""
    spec = operation_spec(operation, operation_specs=operation_specs)
    if spec is None:
        return ()
    if task_kind is not None and task_kind not in spec.task_kinds:
        return ()
    ports = spec.inputs if direction == Direction.READ else spec.destinations
    if not ports:
        return ()
    catalog_entries = CAPABILITIES if capabilities is None else capabilities
    matches: list[tuple[str, Capability, OperationInputPort]] = []
    for port in ports:
        if port.direction != direction:
            continue
        target_op = port.capability_operation or spec.operation
        match_kind = None if port.capability_operation is not None else task_kind
        for key, capability in catalog_entries.items():
            if not capability.supports(target_op, port.resource_kind, direction, task_kind=match_kind):
                continue
            if not _configured(capability) or (
                capability.provider == "google_drive" and operation != "disk.list_folder"
            ):
                continue
            if target_op == "crm.read":
                # Historical plans and direct connector calls may use get/search.
                # The task worker supplies neither an entity_id nor a search query.
                from app.integrations.catalog.bitrix_read_operations import READ_OPERATIONS

                read = READ_OPERATIONS.get(key.removeprefix("bitrix24.")) if key.startswith("bitrix24.") else None
                if read is None or read.one or read.search_filter:
                    continue
            matches.append((key, capability, port))
    return tuple(matches)
