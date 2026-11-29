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


class PinKind(StrEnum):
    VK_CREDENTIAL = "vk_credential"
    GRANT = "grant"
    ACCOUNT = "account"
    PATH_ONLY = "path_only"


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


CAPABILITIES = MappingProxyType(
    {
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
        "bitrix24.tasks.list": Capability("bitrix24", ResourceKind.PORTAL, "bitrix24_task_projection"),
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
        ),
        "telegram.session.read": Capability(
            "telegram",
            ResourceKind.SOCIAL_SOURCE,
            "social_collection",
            "session",
            pin_kind=PinKind.GRANT,
            platform_type=PlatformType.TELEGRAM,
            dynamic_social_scope=True,
        ),
        "telegram.bot.read": Capability(
            "telegram", ResourceKind.SOCIAL_SOURCE, None, installation_keys=("TELEGRAM_BOT_TOKEN",)
        ),
    }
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
        and capability.handler is not None
        and capability.direction == Direction.READ
    }
