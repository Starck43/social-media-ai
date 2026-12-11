"""Social network capabilities and grouped analysis catalog for scenarios."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.types import AnalysisType


@dataclass(frozen=True)
class PlatformCapabilitySummary:
    key: str
    label: str
    available: bool
    summary: str
    supports_comments: bool
    supports_engagement: bool
    supports_profiles: bool


def _platform_summaries() -> tuple[PlatformCapabilitySummary, ...]:
    from app.services.collection.adapters.telegram import TELEGRAM_CAPABILITIES
    from app.services.collection.adapters.vk import VK_CAPABILITIES

    return (
        PlatformCapabilitySummary(
            key="vk",
            label="ВКонтакте",
            available=True,
            summary="Посты, комментарии, лайки/репосты и профили — доступны все виды анализа",
            supports_comments=bool(VK_CAPABILITIES.comments),
            supports_engagement=bool(VK_CAPABILITIES.likes or VK_CAPABILITIES.reposts),
            supports_profiles=bool(VK_CAPABILITIES.profiles),
        ),
        PlatformCapabilitySummary(
            key="telegram",
            label="Telegram",
            available=True,
            summary="Публикации каналов и групп — только анализ контента (без реакций, комментариев и профилей)",
            supports_comments=bool(TELEGRAM_CAPABILITIES.comments),
            supports_engagement=bool(TELEGRAM_CAPABILITIES.likes or TELEGRAM_CAPABILITIES.reposts),
            supports_profiles=bool(TELEGRAM_CAPABILITIES.profiles),
        ),
        PlatformCapabilitySummary(
            key="max",
            label="MAX",
            available=False,
            summary="Сбор публикаций из MAX пока недоступен — поддерживается только отправка дайджестов",
            supports_comments=False,
            supports_engagement=False,
            supports_profiles=False,
        ),
    )


_CONTENT_TYPES: tuple[str, ...] = (
    "sentiment",
    "topics",
    "keywords",
    "trends",
    "toxicity",
    "brand_mentions",
    "competitor",
    "intent",
    "hashtag_analysis",
    "influencer",
)
_AUDIENCE_TYPES: tuple[str, ...] = (
    "engagement",
    "viral_detection",
    "demographics",
)

_ANALYSIS_PLATFORM_SUPPORT: dict[str, tuple[str, ...]] = {
    **{key: ("vk", "telegram") for key in _CONTENT_TYPES},
    **{key: ("vk",) for key in _AUDIENCE_TYPES},
}

_ANALYSIS_SHORT_HINTS: dict[str, str] = {
    "sentiment": "Тон и эмоции публикаций",
    "topics": "Главные темы обсуждений",
    "keywords": "Ключевые слова и сущности",
    "trends": "Растущие тренды и сдвиги",
    "toxicity": "Резкий и конфликтный контент",
    "brand_mentions": "Упоминания вашего бренда",
    "competitor": "Активность и сравнение конкурентов",
    "intent": "Запросы на покупку и обращения",
    "hashtag_analysis": "Хэштеги и их контекст",
    "influencer": "Ключевые авторы и лидеры мнений",
    "engagement": "Лайки, репосты и комментарии (VK)",
    "viral_detection": "Вирусное распространение (VK)",
    "demographics": "Профиль аудитории и авторы (VK)",
}


def social_analysis_catalog() -> dict[str, Any]:
    """Structured social capabilities and analysis groups for web UI and chat tools."""
    by_value = AnalysisType.as_dict()

    def _build_items(keys: tuple[str, ...]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for key in keys:
            member = by_value.get(key)
            if member is None:
                continue
            platforms = _ANALYSIS_PLATFORM_SUPPORT.get(key, ("vk", "telegram"))
            vk_only = platforms == ("vk",)
            items.append(
                {
                    "value": member.db_value,
                    "label": member.display_name,
                    "hint": _ANALYSIS_SHORT_HINTS.get(key, ""),
                    "platforms": list(platforms),
                    "vk_only": vk_only,
                }
            )
        return items

    platforms = [
        {
            "key": p.key,
            "label": p.label,
            "available": p.available,
            "summary": p.summary,
            "supports_comments": p.supports_comments,
            "supports_engagement": p.supports_engagement,
            "supports_profiles": p.supports_profiles,
        }
        for p in _platform_summaries()
    ]
    groups = [
        {
            "key": "content",
            "label": "Контент и смысл",
            "note": "ВКонтакте и Telegram",
            "items": _build_items(_CONTENT_TYPES),
        },
        {
            "key": "audience",
            "label": "Активность и аудитория",
            "note": "Только ВКонтакте (нужны реакции, комментарии или профили)",
            "items": _build_items(_AUDIENCE_TYPES),
        },
    ]
    return {"platforms": platforms, "groups": groups}


_TASK_TYPE_FOCUS_OPTIONS: dict[str, list[dict[str, str]]] = {
    "mail": [
        {
            "value": "urgent_requests",
            "label": "Срочные запросы",
            "hint": "Письма, требующие быстрого ответа или эскалации",
        },
        {
            "value": "commitments",
            "label": "Договорённости и сроки",
            "hint": "Обещания, дедлайны и ответственные по переписке",
        },
        {
            "value": "unanswered_questions",
            "label": "Вопросы без ответа",
            "hint": "Открытые вопросы клиентов и коллег в цепочках писем",
        },
        {
            "value": "sentiment_tone",
            "label": "Тон и риски эскалации",
            "hint": "Недовольство, напряжённые диалоги и спорные ситуации",
        },
    ],
    "documents": [
        {
            "value": "key_terms",
            "label": "Ключевые условия",
            "hint": "Предмет документа, права и ограничения сторон",
        },
        {
            "value": "amounts_dates",
            "label": "Суммы и сроки",
            "hint": "Цифры, платежи, этапы и контрольные даты",
        },
        {
            "value": "risks_discrepancies",
            "label": "Риски и расхождения",
            "hint": "Противоречия, штрафы и неоднозначные формулировки",
        },
        {
            "value": "obligations",
            "label": "Обязательства сторон",
            "hint": "Кто, что и к какому сроку должен выполнить",
        },
    ],
    "general": [
        {
            "value": "key_facts",
            "label": "Главные факты",
            "hint": "Суть материалов без лишней воды",
        },
        {
            "value": "action_items",
            "label": "Следующие шаги",
            "hint": "Конкретные действия и решения по итогам разбора",
        },
        {
            "value": "risks",
            "label": "Риски и пробелы",
            "hint": "Слабые места, нехватка данных и открытые вопросы",
        },
        {
            "value": "summary_table",
            "label": "Структурированная сводка",
            "hint": "Группировка выводов по темам и категориям",
        },
    ],
}


def task_type_focus_catalog() -> dict[str, list[dict[str, str]]]:
    """Structured focus options for non-social task types (mail, documents, general)."""
    return {key: [dict(item) for item in items] for key, items in _TASK_TYPE_FOCUS_OPTIONS.items()}
