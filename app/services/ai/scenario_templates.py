"""
Scenario templates — global base presets managed by superusers in `/admin` with in-code defaults.

Active rows from `scenario_templates` are shared read-only across all workspaces so every
user can create a personal/workspace `AgentScenario` from a template or start from scratch.
When the DB table is unavailable (e.g., source-only unit tests) or empty, callers transparently
fall back to the in-code `TEMPLATES` catalog so web UI and chat agent stay identical.
"""

from __future__ import annotations

import logging
from copy import deepcopy
from typing import Any, Optional

from app.types import AnalysisType, PromptVariable, ScenarioTaskType, ThinkingEffort

logger = logging.getLogger(__name__)

PRESET_FIELDS: tuple[str, ...] = (
    "name",
    "description",
    "task_type",
    "thinking_effort",
    "include_media",
    "content_types",
    "analysis_types",
    "prompt_variables",
    "scope",
    "base_prompt",
    "media_overrides",
    "summary_prompt",
)

TEMPLATES: dict[str, dict[str, Any]] = {
    "brand_monitoring": {
        "name": "Мониторинг бренда",
        "description": "Упоминания бренда, их тональность, контекст и ключевые слова вокруг них.",
        "task_type": "social",
        "thinking_effort": "medium",
        "include_media": True,
        "content_types": ["text", "image", "video"],
        "analysis_types": ["brand_mentions", "sentiment", "keywords"],
        "prompt_variables": ["platform", "source_name", "date_range", "total_posts", "brands", "payload_instruction"],
        "scope": {"keywords": {"max_keywords": 10}, "relevance_filter": True, "min_confidence": 0.6},
        "base_prompt": (
            "Ты — бренд-аналитик. Найди все упоминания бренда в публикациях и комментариях, "
            "определи тональность каждого упоминания (позитивная, негативная, нейтральная, вопрос) "
            "и выдели ключевые слова и темы, рядом с которыми бренд появляется чаще всего."
        ),
        "sort_order": 10,
    },
    "competitor_watch": {
        "name": "Мониторинг конкурентов",
        "description": "Активность конкурентов, их новые предложения, кампании и реакция аудитории.",
        "task_type": "social",
        "thinking_effort": "medium",
        "include_media": True,
        "content_types": ["text", "image", "video"],
        "analysis_types": ["competitor", "sentiment", "trends"],
        "prompt_variables": [
            "platform",
            "source_name",
            "date_range",
            "total_posts",
            "total_reactions",
            "competitors",
            "payload_instruction",
        ],
        "scope": {},
        "base_prompt": (
            "Ты — аналитик конкурентной разведки. Сравни активность конкурентов: "
            "их новые продукты, акции, инфоповоды и реакцию аудитории. "
            "Покажи, кто из конкурентов активнее, какие форматы вызывают наибольший отклик и почему."
        ),
        "sort_order": 20,
    },
    "customer_support": {
        "name": "Контроль поддержки и обращений",
        "description": "Обращения, жалобы и вопросы клиентов: тональность, срочность и темы проблем.",
        "task_type": "social",
        "thinking_effort": "medium",
        "include_media": True,
        "content_types": ["text", "image", "video"],
        "analysis_types": ["sentiment", "keywords", "intent"],
        "prompt_variables": ["platform", "source_name", "date_range", "total_comments", "payload_instruction"],
        "scope": {"relevance_filter": True, "min_confidence": 0.6},
        "base_prompt": (
            "Ты — аналитик службы поддержки. Собери обращения, жалобы и вопросы клиентов, "
            "определи их тональность и главную причину обращения. Отдели реальные проблемы, "
            "требующие ответа команды, от обычных обсуждений."
        ),
        "sort_order": 30,
    },
    "trend_spotter": {
        "name": "Поиск трендов и вирусных тем",
        "description": "Новые темы, набирающие обороты, и публикации с высокой вовлечённостью.",
        "task_type": "social",
        "thinking_effort": "medium",
        "include_media": True,
        "content_types": ["text", "image", "video"],
        "analysis_types": ["trends", "keywords", "topics", "viral_detection"],
        "prompt_variables": [
            "platform",
            "source_name",
            "date_range",
            "total_posts",
            "total_reactions",
            "avg_reactions",
            "payload_instruction",
        ],
        "scope": {},
        "base_prompt": (
            "Ты — тренд-аналитик. Определи, какие темы набирают обороты в публикациях, "
            "и выдели публикации с необычно высоким откликом аудитории. "
            "Отдельно отметь новые темы, которые только появились в обсуждениях."
        ),
        "sort_order": 40,
    },
    "toxicity_guard": {
        "name": "Контроль токсичности и рисков",
        "description": "Резкий, оскорбительный и конфликтный контент в постах и комментариях.",
        "task_type": "social",
        "thinking_effort": "low",
        "include_media": False,
        "content_types": ["text"],
        "analysis_types": ["toxicity", "sentiment"],
        "prompt_variables": ["platform", "source_name", "date_range", "total_comments", "trigger_condition"],
        "scope": {},
        "base_prompt": (
            "Ты — модератор контента и специалист по репутационным рискам. "
            "Найди резкие, оскорбительные и провокационные высказывания, оцени уровень токсичности "
            "и кратко объясни, почему каждое сообщение требует внимания."
        ),
        "sort_order": 50,
    },
    "user_activity_tracker": {
        "name": "Отслеживание активности и мероприятий",
        "description": "Хронология публикаций, комментариев, лайков и участия авторов в событиях по дням.",
        "task_type": "social",
        "thinking_effort": "high",
        "include_media": True,
        "content_types": ["text", "image", "video"],
        "analysis_types": ["topics", "sentiment", "engagement", "influencer"],
        "prompt_variables": [
            "platform",
            "source_name",
            "source_type",
            "date_range",
            "total_posts",
            "user_activity_summary",
            "liked_posts_count",
            "comments_to_others_count",
            "payload_instruction",
        ],
        "scope": {},
        "base_prompt": (
            "Проанализируй активность авторов и сообществ по дням. "
            "Для каждого значимого события зафиксируй тип действия (пост, комментарий, реакция), "
            "контекст, упомянутых людей, бренды или мероприятия и краткий итог."
        ),
        "sort_order": 60,
    },
    "mail_urgent_triage": {
        "name": "Срочные письма и договорённости",
        "description": "Выделение срочных обращений, обязательств, сроков и вопросов без ответа в переписке.",
        "task_type": "mail",
        "thinking_effort": "medium",
        "include_media": False,
        "content_types": ["text"],
        "analysis_types": [],
        "prompt_variables": ["source_name", "date_range", "payload_instruction"],
        "scope": {"focus_options": ["urgent_requests", "commitments", "unanswered_questions"]},
        "base_prompt": (
            "Ты — ассистент по разбору деловой переписки. Проанализируй письма и сообщения: "
            "выдели срочные запросы, конкретные договорённости, сроки исполнения и вопросы, ожидающие ответа."
        ),
        "sort_order": 110,
    },
    "document_review": {
        "name": "Проверка документов и рисков",
        "description": "Ключевые условия, суммы, сроки, обязательства сторон и спорные моменты в документах.",
        "task_type": "documents",
        "thinking_effort": "high",
        "include_media": True,
        "content_types": ["text", "image"],
        "analysis_types": [],
        "prompt_variables": ["source_name", "date_range", "payload_instruction"],
        "scope": {"focus_options": ["key_terms", "amounts_dates", "risks_discrepancies"]},
        "base_prompt": (
            "Ты — эксперт по проверке рабочих документов. Изучи содержимое материалов: "
            "зафиксируй основные условия, суммы, даты, обязательства сторон, расхождения и потенциальные риски."
        ),
        "sort_order": 210,
    },
    "general_summary": {
        "name": "Краткая сводка материалов",
        "description": "Универсальный разбор произвольных данных с выделением сути, фактов и следующих шагов.",
        "task_type": "general",
        "thinking_effort": "medium",
        "include_media": True,
        "content_types": ["text", "image", "video"],
        "analysis_types": [],
        "prompt_variables": ["source_name", "date_range", "payload_instruction"],
        "scope": {"focus_options": ["key_facts", "action_items"]},
        "base_prompt": (
            "Ты — универсальный аналитик. Систематизируй предоставленные материалы, "
            "выдели главные факты, ключевые выводы и рекомендуемые следующие шаги."
        ),
        "sort_order": 310,
    },
    "crm_contacts_to_core": {
        "name": "Контакты из CRM в контактное ядро",
        "description": (
            "Читает контакты из подключённой CRM, убирает дубликаты и готовит их для контактного ядра. "
            "Первый запуск — пробный: показывает, что будет создано, и ничего не записывает до подтверждения."
        ),
        "task_type": "crm",
        "thinking_effort": "low",
        "include_media": False,
        "content_types": ["text"],
        "analysis_types": [],
        "prompt_variables": ["source_name", "date_range", "payload_instruction"],
        "scope": {
            "crm": {
                "entity_kind": "contact",
                "dedup_key": "email",
                "destination": "contact_core",
                "dry_run": True,
                "max_items": 200,
            },
            "pii": {"fields": "mapping_only", "birthdate": "encrypted", "custom_fields": "allowlist"},
        },
        "base_prompt": (
            "Ты помогаешь перенести контакты из CRM в контактное ядро. "
            "Сопоставь только поля из заданного соответствия, "
            "не выводи персональные данные за его пределами, отметь найденные дубликаты по ключу сопоставления "
            "и опиши, что будет создано или обновлено. При пробном запуске ничего не записывай."
        ),
        "sort_order": 400,
    },
    "crm_duplicate_contacts": {
        "name": "Поиск дублей контактов в CRM",
        "description": (
            "Находит возможные дубликаты контактов в подключённой CRM по ключу сопоставления (email, телефон или "
            "внешний ID) с группировкой по каждому подключению. Только чтение и пробный предпросмотр без изменений."
        ),
        "task_type": "crm",
        "thinking_effort": "low",
        "include_media": False,
        "content_types": ["text"],
        "analysis_types": [],
        "prompt_variables": ["source_name", "date_range", "payload_instruction"],
        "scope": {
            "crm": {
                "entity_kind": "contact",
                "dedup_key": "email",
                "destination": "preview",
                "dry_run": True,
                "max_items": 200,
                "field_mapping": {
                    "display_name": "NAME",
                    "last_name": "LAST_NAME",
                    "email": "EMAIL",
                    "phone": "PHONE",
                },
            },
            "crm_mode": "duplicates",
            "pii": {
                "fields": "mapping_only",
                "birthdate": "encrypted",
                "custom_fields": "allowlist",
                "plaintext_in_artifacts": False,
            },
        },
        "base_prompt": (
            "Ты помогаешь найти дубликаты контактов в CRM. Используй только поля из crm.field_mapping, "
            "группируй найденные совпадения отдельно по каждому подключению и не выводи открытый текст ПДн "
            "в сводке и артефактах. Никаких изменений и записей в CRM не выполняй."
        ),
        "sort_order": 410,
    },
    "crm_upcoming_birthdays": {
        "name": "Ближайшие дни рождения и черновики поздравлений",
        "description": (
            "Отбирает контакты с ближайшими днями рождения по расписанию напоминаний 7/3/1 день (P14-T04) и "
            "готовит безопасные черновики поздравлений. Отправка требует согласия контакта и подтверждения."
        ),
        "task_type": "crm",
        "thinking_effort": "medium",
        "include_media": False,
        "content_types": ["text"],
        "analysis_types": [],
        "prompt_variables": ["source_name", "date_range", "payload_instruction"],
        "scope": {
            "crm": {
                "entity_kind": "contact",
                "dedup_key": "external_id",
                "destination": "preview",
                "dry_run": True,
                "max_items": 200,
                "field_mapping": {
                    "display_name": "NAME",
                    "last_name": "LAST_NAME",
                    "birthdate": "BIRTHDATE",
                },
            },
            "crm_mode": "birthdays",
            "greetings": {
                "contract": "p14_t04",
                "reminder_days": [7, 3, 1],
                "lookahead_days": 7,
                "allowlisted_context_keys": [
                    "display_name",
                    "event_type",
                    "company_title",
                    "post",
                    "years_turning",
                    "tone",
                ],
                "tone": "warm_professional",
                "approval_capability": "crm.greeting_send.v1",
                "send_enabled": False,
            },
            "pii": {
                "fields": "mapping_only",
                "birthdate": "encrypted",
                "custom_fields": "allowlist",
                "plaintext_in_artifacts": False,
            },
        },
        "base_prompt": (
            "Ты помогаешь подготовить черновики поздравлений с днём рождения по правилам P14-T04 "
            "(напоминания за 7, 3 и 1 день). Используй только разрешённые поля из crm.field_mapping, "
            "не включай открытые даты рождения и ПДн в артефакты и не отправляй сообщения без подтверждения."
        ),
        "sort_order": 420,
    },
    "crm_deals_digest": {
        "name": "Дайджест сделок из CRM",
        "description": (
            "Собирает дайджест открытых сделок из подключённой CRM с разбивкой по стадиям и отметкой "
            "зависших сделок без обновлений. Несколько подключений группируются раздельно, только чтение."
        ),
        "task_type": "crm",
        "thinking_effort": "medium",
        "include_media": False,
        "content_types": ["text"],
        "analysis_types": [],
        "prompt_variables": ["source_name", "date_range", "payload_instruction"],
        "scope": {
            "crm": {
                "entity_kind": "deal",
                "dedup_key": "external_id",
                "destination": "preview",
                "dry_run": True,
                "max_items": 200,
                "filter": {"CLOSED": False},
                "field_mapping": {
                    "title": "TITLE",
                    "stage_id": "STAGE_ID",
                    "opportunity": "OPPORTUNITY",
                    "currency_id": "CURRENCY_ID",
                    "date_modify": "DATE_MODIFY",
                },
            },
            "crm_mode": "deals_digest",
            "digest": {
                "stale_days": 7,
                "group_by_connection": True,
                "group_by_stage": True,
            },
            "pii": {
                "fields": "mapping_only",
                "birthdate": "encrypted",
                "custom_fields": "allowlist",
                "plaintext_in_artifacts": False,
            },
        },
        "base_prompt": (
            "Ты готовишь дайджест открытых сделок из CRM. Используй только поля из crm.field_mapping, "
            "выдели стадии и сделки без обновлений, сгруппируй результат по каждому подключению и не переноси "
            "персональные данные клиентов в артефакты. Стадии и поля сделок в CRM не изменяй."
        ),
        "sort_order": 430,
    },
}


def _row_to_preset(row: Any) -> dict[str, Any]:
    task_type = ScenarioTaskType.normalize(getattr(row, "task_type", None))
    effort = ThinkingEffort.normalize(getattr(row, "thinking_effort", None))
    include_media = bool(getattr(row, "include_media", True))
    content_types = list(
        getattr(row, "content_types", None) or (["text", "image", "video"] if include_media else ["text"])
    )
    prompt_vars = PromptVariable.normalize_list(
        getattr(row, "prompt_variables", None)
        or (getattr(row, "scope", None) or {}).get("prompt_variables")
        or PromptVariable.default_for_task_type(task_type),
        task_type=task_type,
    )
    return {
        "id": getattr(row, "id", None),
        "key": str(getattr(row, "slug", "")),
        "slug": str(getattr(row, "slug", "")),
        "name": getattr(row, "name", "") or "",
        "description": getattr(row, "description", None) or "",
        "task_type": task_type,
        "task_type_label": ScenarioTaskType(task_type).label,
        "thinking_effort": effort,
        "thinking_effort_label": ThinkingEffort(effort).label,
        "include_media": include_media,
        "media_label": "Текст и медиа" if include_media else "Только текст",
        "content_types": content_types,
        "analysis_types": list(getattr(row, "analysis_types", None) or []),
        "prompt_variables": prompt_vars,
        "scope": deepcopy(getattr(row, "scope", None) or {}),
        "base_prompt": getattr(row, "base_prompt", None) or "",
        "sort_order": int(getattr(row, "sort_order", 100) or 100),
        "source": "db",
    }


def _static_preset_item(key: str, preset: dict[str, Any]) -> dict[str, Any]:
    task_type = ScenarioTaskType.normalize(preset.get("task_type"))
    effort = ThinkingEffort.normalize(preset.get("thinking_effort"))
    include_media = bool(preset.get("include_media", bool(set(preset.get("content_types") or []) - {"text"})))
    prompt_vars = PromptVariable.normalize_list(
        preset.get("prompt_variables") or PromptVariable.default_for_task_type(task_type),
        task_type=task_type,
    )
    return {
        "id": None,
        "key": key,
        "slug": key,
        "name": preset["name"],
        "description": preset.get("description") or "",
        "task_type": task_type,
        "task_type_label": ScenarioTaskType(task_type).label,
        "thinking_effort": effort,
        "thinking_effort_label": ThinkingEffort(effort).label,
        "include_media": include_media,
        "media_label": "Текст и медиа" if include_media else "Только текст",
        "content_types": list(
            preset.get("content_types") or (["text", "image", "video"] if include_media else ["text"])
        ),
        "analysis_types": list(preset.get("analysis_types") or []),
        "prompt_variables": prompt_vars,
        "scope": deepcopy(preset.get("scope") or {}),
        "base_prompt": preset.get("base_prompt") or "",
        "sort_order": int(preset.get("sort_order", 100)),
        "source": "builtin",
    }


def template_keys() -> list[str]:
    """Built-in preset slugs, in declaration order."""
    return list(TEMPLATES)


def get_template(key: str) -> Optional[dict[str, Any]]:
    """One built-in preset by slug, or None."""
    norm = (key or "").strip().lower()
    preset = TEMPLATES.get(norm)
    return _static_preset_item(norm, preset) if preset else None


def list_templates(*, task_type: str | None = None) -> list[dict[str, Any]]:
    """Sync in-code template summaries (used by sync callers and fallback)."""
    tt_filter = ScenarioTaskType.normalize(task_type, default="") if task_type else ""
    items = []
    for key, preset in TEMPLATES.items():
        item = _static_preset_item(key, preset)
        if tt_filter and item["task_type"] != tt_filter:
            continue
        items.append(
            {
                "key": item["key"],
                "name": item["name"],
                "description": item["description"],
                "task_type": item["task_type"],
                "thinking_effort": item["thinking_effort"],
                "include_media": item["include_media"],
                "content_types": item["content_types"],
                "analysis_types": item["analysis_types"],
                "prompt_variables": item["prompt_variables"],
            }
        )
    return items


async def load_templates(*, task_type: str | None = None, include_inactive: bool = False) -> list[dict[str, Any]]:
    """Load active global templates from DB (`scenario_templates`), falling back to in-code defaults."""
    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.models import ScenarioTemplate

    tt_filter = ScenarioTaskType.normalize(task_type, default="") if task_type else ""
    try:
        async with async_session_maker() as session:
            stmt = select(ScenarioTemplate)
            if not include_inactive:
                stmt = stmt.where(ScenarioTemplate.is_active.is_(True))
            if tt_filter:
                stmt = stmt.where(ScenarioTemplate.task_type == tt_filter)
            stmt = stmt.order_by(ScenarioTemplate.sort_order, ScenarioTemplate.id)
            rows = list((await session.scalars(stmt)).all())
            if rows:
                return [_row_to_preset(r) for r in rows]
    except Exception:
        logger.debug("ScenarioTemplate DB lookup unavailable; using built-in templates", exc_info=True)

    return [
        _static_preset_item(key, preset)
        for key, preset in TEMPLATES.items()
        if not tt_filter or ScenarioTaskType.normalize(preset.get("task_type")) == tt_filter
    ]


async def get_template_async(key: str) -> Optional[dict[str, Any]]:
    """Load one active global template by slug from DB, with built-in fallback."""
    from sqlalchemy import select

    from app.core.database import async_session_maker
    from app.models import ScenarioTemplate

    slug = (key or "").strip().lower()
    if not slug:
        return None
    try:
        async with async_session_maker() as session:
            row = (
                await session.scalars(
                    select(ScenarioTemplate).where(
                        ScenarioTemplate.slug == slug,
                        ScenarioTemplate.is_active.is_(True),
                    )
                )
            ).first()
            if row is not None:
                return _row_to_preset(row)
    except Exception:
        logger.debug("ScenarioTemplate DB get unavailable; falling back to built-in", exc_info=True)
    return get_template(slug)


def _allowed(enum_cls: Any) -> str:
    values = getattr(enum_cls, "all_db_values", None)
    return ", ".join(values() if callable(values) else [m.db_value for m in enum_cls])


def _enum_values(values: Any, enum_cls: Any, label: str) -> list[str]:
    if not values:
        return []
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{label.capitalize()}: ожидается список, получено {type(values).__name__}")
    unknown = [v for v in values if enum_cls.get_by_value(v) is None]
    if unknown:
        raise ValueError(f"Неизвестный {label}: {', '.join(map(str, unknown))}. Доступные: {_allowed(enum_cls)}")
    return list(values)


def _enum_value(value: Any, enum_cls: Any, label: str) -> Optional[str]:
    if value in (None, ""):
        return None
    if enum_cls.get_by_value(value) is None:
        raise ValueError(f"Неизвестный {label}: {value}. Доступные: {_allowed(enum_cls)}")
    return value


def _expand_preset_dict(preset: dict[str, Any], overrides: Optional[dict[str, Any]] = None) -> "ScenarioDraft":
    from app.services.ai.scenario_builder import ScenarioBuilder, ScenarioDraft

    overrides = overrides or {}
    unknown = sorted(set(overrides) - set(PRESET_FIELDS))
    if unknown:
        raise ValueError(f"Неизвестные поля сценария: {', '.join(unknown)}")

    task_type = ScenarioTaskType.normalize(overrides.get("task_type") or preset.get("task_type"))
    thinking_effort = ThinkingEffort.normalize(overrides.get("thinking_effort") or preset.get("thinking_effort"))

    if overrides.get("include_media") is not None:
        content_types = ScenarioBuilder.content_types_for_media(bool(overrides["include_media"]))
    elif overrides.get("content_types") is not None:
        content_types = ScenarioBuilder.normalize_media_types(overrides["content_types"])
    else:
        content_types = list(preset.get("content_types") or ["text", "image", "video"])

    analysis_types = (
        _enum_values(overrides.get("analysis_types"), AnalysisType, "тип анализа")
        if overrides.get("analysis_types") is not None
        else list(preset.get("analysis_types") or [])
    )
    if task_type != "social":
        analysis_types = []

    merged: dict[str, Any] = {
        "name": preset["name"],
        "description": preset.get("description") or "",
        "task_type": task_type,
        "thinking_effort": thinking_effort,
        "content_types": content_types,
        "analysis_types": analysis_types,
        "base_prompt": preset.get("base_prompt"),
        "summary_prompt": preset.get("summary_prompt"),
        "media_overrides": dict(preset.get("media_overrides") or {}),
    }

    scope = ScenarioBuilder.build_scope_template(merged["analysis_types"])
    for analysis_type in merged["analysis_types"]:
        preset_config = (preset.get("scope") or {}).get(analysis_type)
        if preset_config:
            scope[analysis_type] = {**scope.get(analysis_type, {}), **preset_config}
    for k, v in (preset.get("scope") or {}).items():
        if k not in merged["analysis_types"]:
            scope[k] = deepcopy(v)

    prompt_vars = PromptVariable.normalize_list(
        (
            overrides.get("prompt_variables")
            if overrides.get("prompt_variables") is not None
            else (
                preset.get("prompt_variables")
                or scope.get("prompt_variables")
                or PromptVariable.default_for_task_type(task_type)
            )
        ),
        task_type=task_type,
    )
    scope["prompt_variables"] = prompt_vars

    for field, value in overrides.items():
        if field in ("include_media", "content_types", "analysis_types", "prompt_variables"):
            continue
        if field == "scope":
            for analysis_type, config in (value or {}).items():
                if isinstance(config, dict) and isinstance(scope.get(analysis_type), dict):
                    scope[analysis_type] = {**scope.get(analysis_type, {}), **config}
                else:
                    scope[analysis_type] = config
        elif field == "media_overrides":
            merged["media_overrides"] = {**merged["media_overrides"], **(value or {})}
        elif value is not None:
            merged[field] = value

    include_media = bool(set(ScenarioBuilder.media_types_for(merged["content_types"])) - {"text"})
    return ScenarioDraft(
        name=(merged["name"] or preset["name"]).strip()[:255],
        task_type=task_type,
        thinking_effort=thinking_effort,
        is_active=True,
        content_types=merged["content_types"],
        analysis_types=merged["analysis_types"],
        scope=ScenarioBuilder.sanitize_scope(scope, merged["analysis_types"]),
        base_prompt=merged["base_prompt"],
        media_overrides=merged["media_overrides"],
        summary_prompt=merged["summary_prompt"],
        description=merged["description"],
        llm_strategy=ThinkingEffort(thinking_effort).to_llm_strategy(include_media),
    )


def expand_template(key: str, overrides: Optional[dict[str, Any]] = None) -> "ScenarioDraft":
    """Build a `ScenarioDraft` from an in-code preset plus overrides."""
    preset = get_template(key)
    if preset is None:
        raise ValueError(f"Неизвестный шаблон: {key}. Доступные: {', '.join(template_keys())}")
    return _expand_preset_dict(preset, overrides)


async def expand_template_async(key: str, overrides: Optional[dict[str, Any]] = None) -> "ScenarioDraft":
    """Build a `ScenarioDraft` from a live DB `ScenarioTemplate` (or fallback preset) plus overrides."""
    preset = await get_template_async(key)
    if preset is None:
        available = [t["key"] for t in await load_templates()]
        raise ValueError(f"Неизвестный шаблон: {key}. Доступные: {', '.join(available)}")
    return _expand_preset_dict(preset, overrides)
