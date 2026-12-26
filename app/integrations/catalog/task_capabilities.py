"""Task operation catalog. Provider setup descriptors do not authorize operations."""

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
            "yandex_mail", ResourceKind.MAIL_FOLDER, "imap_sync", "app_password", task_ports=_MAIL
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


def task_source_ports(kind: TaskKind, direction: Direction = Direction.READ):
    """Declared ports, not account discovery, execution grants, or a second registry."""
    return tuple(
        (key, capability, port.operation)
        for key, capability in CAPABILITIES.items()
        for port in capability.task_ports
        if port.kind == kind and capability.supports(port.operation, capability.kind, direction, task_kind=kind)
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
