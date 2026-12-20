"""Read-only projections for the source directory. Never send binding pins to HTML."""

import asyncio
import re

from app.core.database import async_session_maker
from app.integrations.catalog import PROVIDERS
from app.integrations.catalog.task_capabilities import Direction, TaskKind, task_source_ports
from app.services.planner.canonical_tasks import task_service
from app.services.social.connections import CONNECTIONS, ConnectionSpec
from app.services.task_source_eligibility import eligible_sources, social_sources
from app.types import ActionType

from .section_services import INTERACTIVE_PLATFORMS

RESOURCE_LABELS = {"mail_folder": "Почта", "disk_folder": "Облачный диск", "crm": "CRM"}


def source_service_specs() -> tuple[ConnectionSpec, ...]:
    """List task-source connectors for which this web surface has an interactive flow."""
    providers = {
        capability.provider
        for kind in TaskKind
        for _, capability, _ in task_source_ports(kind, Direction.READ)
    }
    platforms = {PROVIDERS[provider].platform for provider in providers if provider in PROVIDERS}
    return tuple(spec for spec in CONNECTIONS if spec.platform in platforms & INTERACTIVE_PLATFORMS)


async def directory(can_select: bool):
    result = {"connectors": source_service_specs(), "resources": [], "selectable": set(), "limited": False}
    if not can_select:
        return result
    try:
        # Use the same admission checks as the editor, including private lane exclusion.
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            result["selectable"] = {item["id"] for item in await social_sources(session, identity)}
        for kind in (TaskKind.MAIL, TaskKind.DOCUMENTS, TaskKind.CRM):
            choices = await eligible_sources(kind.value)
            result["limited"] |= choices["truncated"]
            for item in choices["sources"]:
                resource = item["resource_kind"]
                if resource in RESOURCE_LABELS:
                    result["resources"].append(
                        {
                            "title": item["label"],
                            "kind": RESOURCE_LABELS[resource],
                            "path": item["binding"].get("path"),
                            "platform": "email" if resource == "mail_folder" else item["provider"],
                        }
                    )
    except PermissionError:
        result.update(resources=[], selectable=set(), limited=True)
    return result


async def check_source(source_id: int) -> str:
    """Resolve the actor's current choice again. No collection or history reads."""
    from app.models import Platform
    from app.services.social.factory import get_social_client
    from app.services.social.vk_access import parse_vk_selection
    from app.services.social.vk_task_access import vk_task_access_scope
    from app.types import PlatformType

    async with async_session_maker() as session:
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        choices = await social_sources(session, identity, [source_id])
    if not choices:
        return "Источник недоступен для выбора. Проверьте подключение и права."
    item = choices[0]
    if item["query_anchor"]:
        return "Это поисковый запрос. Отдельной страницы для проверки нет."
    if item["platform"] != "vk":
        return "Доступ в приложении подтверждён. Проверка на платформе недоступна."
    platform = await Platform.objects.filter(platform_type=PlatformType.VK).first()
    if not platform or not platform.is_active:
        return "Платформа отключена."
    pin = parse_vk_selection(item["pin"]["selection"])
    with vk_task_access_scope(pin, tenant_id=identity[0], actor_id=identity[1], canonical_read=True):
        return await vk_identity(get_social_client(platform), item["source_type"], item["external_id"])


async def vk_identity(client, kind, external_id):
    """Check only the identity requested. A missing result can also mean restricted visibility."""
    group = kind in {"group", "public", "event", "page", "channel", "market", "supergroup", "broadcast"}
    if not group and kind != "user":
        return "Для этого типа проверка недоступна."
    key = external_id.strip()
    prefix = r"(?:-|club|public|event)" if group else r"id"
    key = re.sub(rf"^{prefix}(?=[0-9]+$)", "", key)
    if not re.fullmatch(r"[a-zA-Z0-9_.]{1,100}", key):
        return "Проверьте идентификатор источника."
    async with asyncio.timeout(8):
        found = await (client.resolve_group(key) if group else client.resolve_user(key))
    if found:
        if key.isdigit():
            matched = found.get("id") == int(key) * (-1 if group else 1)
        else:
            matched = (found.get("screen_name") or "").casefold() == key.casefold()
        if matched:
            return "Страница найдена. Чтение публикаций не проверялось."
    return "Страница не найдена или скрыта. Проверьте адрес и права доступа."
