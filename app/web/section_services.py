"""Section-specific recommended services for empty-state onboarding sidebars.

Reuses the exact same `ConnectionSpec` catalog and live `panel_states(request)`
projections as `/web/sources`, keeping every sidebar button wired to the
in-place `#source-connect-dialog` flow without duplicating connector metadata.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import Request

from app.services.social.connections import CONNECTIONS_BY_PLATFORM, ConnectionSpec

# Only platforms backed by the interactive `#source-connect-dialog` flow
# (`X-Source-Connect` in `/web/settings?tab=connections` and `panel_states`).
INTERACTIVE_PLATFORMS: frozenset[str] = frozenset(
    {
        "vk",
        "telegram",
        "max",
        "email",
        "onec",
        "yandex_disk",
        "mailru_cloud",
        "google_calendar",
        "yandex_calendar",
        "slack",
    }
)


@dataclass(frozen=True)
class SectionServiceProfile:
    """Right-sidebar service recommendations shown when a left-menu page has no data."""

    panel_title: str
    panel_hint: str
    platforms: tuple[str, ...]


SECTION_SERVICE_PROFILES: dict[str, SectionServiceProfile] = {
    "dashboard": SectionServiceProfile(
        panel_title="Сервисы для старта",
        panel_hint="Подключите каналы, почту и календари — здесь соберётся ваша сводка дня.",
        platforms=("vk", "telegram", "email", "yandex_disk", "google_calendar", "yandex_calendar"),
    ),
    "tasks": SectionServiceProfile(
        panel_title="Сервисы для задач",
        panel_hint="Подключите источники данных и календари, чтобы поручать агенту сбор и анализ.",
        platforms=("vk", "telegram", "email", "yandex_disk", "google_calendar", "yandex_calendar"),
    ),
    "analytics": SectionServiceProfile(
        panel_title="Источники аналитики",
        panel_hint="Подключите каналы и почту, чтобы агент разбирал публикации, темы и тональность.",
        platforms=("vk", "telegram", "email", "yandex_disk"),
    ),
    "digests": SectionServiceProfile(
        panel_title="Каналы для рассылок",
        panel_hint="Подключите мессенджеры и почту для сбора данных и доставки регулярных сводок.",
        platforms=("telegram", "email", "vk", "slack"),
    ),
    "scenarios": SectionServiceProfile(
        panel_title="Сервисы для сценариев",
        panel_hint="Подключите сервисы, с которыми будут работать ваши сценарии разбора и автоматизации.",
        platforms=("vk", "telegram", "max", "email", "yandex_disk", "mailru_cloud", "onec"),
    ),
    "communications": SectionServiceProfile(
        panel_title="Каналы переписки",
        panel_hint="Подключите почту и мессенджеры, чтобы видеть единый входящий поток и черновики ответов.",
        platforms=("email", "telegram", "vk", "slack"),
    ),
    "contacts": SectionServiceProfile(
        panel_title="Источники контактов",
        panel_hint="Подключите каналы общения — адресная книга и приоритеты отправителей заполнятся сами.",
        platforms=("email", "telegram", "vk", "slack"),
    ),
    "documents": SectionServiceProfile(
        panel_title="Хранилища документов",
        panel_hint="Подключите облачные диски, почту или 1С, чтобы сверять версии и работать с цитатами.",
        platforms=("yandex_disk", "mailru_cloud", "email", "onec"),
    ),
    "knowledge": SectionServiceProfile(
        panel_title="Источники базы знаний",
        panel_hint="Подключите диски, почту и каналы — важные фрагменты сохранятся со ссылкой на оригинал.",
        platforms=("yandex_disk", "mailru_cloud", "email", "telegram", "vk"),
    ),
    "files": SectionServiceProfile(
        panel_title="Облачные диски",
        panel_hint="Подключите Яндекс.Диск или Облако Mail.ru, чтобы просматривать папки и файлы.",
        platforms=("yandex_disk", "mailru_cloud"),
    ),
    "cases": SectionServiceProfile(
        panel_title="Сервисы для закупок",
        panel_hint="Подключите почту, облачные диски и 1С для сбора коммерческих предложений и смет.",
        platforms=("email", "yandex_disk", "mailru_cloud", "onec"),
    ),
}


def services_for_section(section: str) -> list[ConnectionSpec]:
    """Return ordered interactive `ConnectionSpec` entries recommended for `section`."""
    profile = SECTION_SERVICE_PROFILES.get(section)
    if profile is None:
        return []
    specs: list[ConnectionSpec] = []
    for platform in profile.platforms:
        if platform not in INTERACTIVE_PLATFORMS:
            continue
        spec = CONNECTIONS_BY_PLATFORM.get(platform)
        if spec is not None:
            specs.append(spec)
    return specs


def section_panel_meta(section: str) -> dict[str, Any]:
    """Static (DB-free) defaults for a section's right-hand services sidebar."""
    profile = SECTION_SERVICE_PROFILES.get(section)
    if profile is None:
        return {
            "section_services": [],
            "services_panel_title": "Подключить сервисы",
            "services_panel_hint": "",
        }
    return {
        "section_services": services_for_section(section),
        "services_panel_title": profile.panel_title,
        "services_panel_hint": profile.panel_hint,
    }


async def section_service_context(request: Request, section: str) -> dict[str, Any]:
    """Build right-sidebar service specs + live per-workspace connector states.

    Safe to call on empty-state renders: if the request lacks an authenticated
    workspace or a provider status read fails, falls back to `{}` states so the
    welcome page renders these statuses as unknown, not unconnected.
    """
    meta = section_panel_meta(section)
    if not meta["section_services"]:
        meta["connector_states"] = {}
        return meta
    user = getattr(getattr(request, "state", None), "web_user", None)
    tenant_id = getattr(getattr(request, "state", None), "tenant_id", None)
    if user is None or not getattr(user, "id", None) or tenant_id is None:
        meta["connector_states"] = {}
        return meta
    try:
        from app.services.social.vk_connections import without_vk_renewal
        from app.web.source_connect import panel_states

        with without_vk_renewal():
            meta["connector_states"] = await panel_states(request)
    except Exception:
        meta["connector_states"] = {}
    return meta
