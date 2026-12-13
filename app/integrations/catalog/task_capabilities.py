"""Task operation catalog. Provider setup descriptors do not authorize operations."""

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from app.types import PlatformType


class Direction(StrEnum):
    READ = "read"
    WRITE = "write"


class ResourceKind(StrEnum):
    MAIL_FOLDER = "mail_folder"
    DISK_FOLDER = "disk_folder"
    PORTAL = "portal"
    PAIRED_ROOT = "paired_root"
    SOCIAL_SOURCE = "social_source"
    CRM = "crm"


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


def _crm_read() -> Capability:
    """CRM read over a verified connection (`crm_read` runtime handler; fail-closed gate enforces release)."""
    return Capability("bitrix24", ResourceKind.CRM, "crm_read", pin_kind=PinKind.CONNECTION)


CAPABILITIES = MappingProxyType(
    {
        "bitrix24.contacts.list": _crm_read(),
        "bitrix24.contacts.search": _crm_read(),
        "bitrix24.contacts.get": _crm_read(),
        "bitrix24.deals.list": _crm_read(),
        "bitrix24.deals.get": _crm_read(),
        "bitrix24.external_tasks.list": _crm_read(),
        "bitrix24.external_tasks.get": _crm_read(),
        # No runtime handler or product entitlement. Only the command registry owns the
        # default-off release and KILL_EXTERNAL_TASK_TRANSITION switch; never a read grant.
        "external_task.transition.v1": Capability(
            "bitrix24", ResourceKind.CRM, None, direction=Direction.WRITE, pin_kind=PinKind.CONNECTION
        ),
        "mailru_mail.headers.read": Capability("mailru_mail", ResourceKind.MAIL_FOLDER, "imap_sync", "app_password"),
        "yandex_mail.headers.read": Capability("yandex_mail", ResourceKind.MAIL_FOLDER, "imap_sync", "app_password"),
        "gmail.headers.read": Capability("gmail", ResourceKind.MAIL_FOLDER, "imap_sync", "app_password"),
        "custom_mail.headers.read": Capability("custom_mail", ResourceKind.MAIL_FOLDER, "imap_sync", "app_password"),
        "yandex_disk.folders.list": Capability(
            "yandex_disk", ResourceKind.DISK_FOLDER, "list_owned_folder", "oauth_token"
        ),
        "mailru_cloud.folders.list": Capability(
            "mailru_cloud", ResourceKind.DISK_FOLDER, "list_owned_folder", "webdav_password"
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
            platform_type=PlatformType.VK,
            dynamic_social_scope=False,
            capability="connector.vk.search",
        ),
        "telegram.session.read": Capability(
            "telegram",
            ResourceKind.SOCIAL_SOURCE,
            "social_collection",
            "session",
            pin_kind=PinKind.GRANT,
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


def dynamic_social_capabilities():
    """Capabilities supported by the legacy all-authorized social plan."""
    return {
        capability.provider: (capability_id, capability)
        for capability_id, capability in CAPABILITIES.items()
        if capability.dynamic_social_scope
        and capability.pin_kind in {PinKind.VK_CREDENTIAL, PinKind.GRANT}
        and capability.kind == ResourceKind.SOCIAL_SOURCE
        and capability.platform_type is not None
        and capability.handler is not None
        and capability.direction == Direction.READ
    }
