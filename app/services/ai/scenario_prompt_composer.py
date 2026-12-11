"""Task-type-aware prompt composition and variable presets for scenarios."""

from __future__ import annotations

import logging
from typing import Any

from app.types import AnalysisType, ScenarioTaskType, ThinkingEffort

logger = logging.getLogger(__name__)


TASK_TYPE_PROMPT_SPECS: dict[str, dict[str, Any]] = {
    "social": {
        "role": "Ты — аналитик публикаций и обсуждений в социальных сетях.",
        "input_label": "МАТЕРИАЛЫ ИЗ СОЦСЕТЕЙ",
        "placeholder": (
            "Например: выдели основные темы, тональность и вопросы клиентов по публикациям "
            "или оставь пустым — агент сам составит промпт при сохранении."
        ),
        "variables": [
            ("text", "Текст публикаций", "Собранные посты и комментарии"),
            ("platform", "Площадка", "ВКонтакте, Telegram и др."),
            ("source_name", "Источник", "Название сообщества, канала или профиля"),
            ("date_range", "Период", "Даты выборки"),
            ("payload_instruction", "Цели из задачи", "Бренды, конкуренты и ключевые фразы задачи"),
        ],
    },
    "mail": {
        "role": "Ты — ассистент по разбору деловой переписки и обращений клиентов.",
        "input_label": "ПИСЬМА И СООБЩЕНИЯ",
        "placeholder": (
            "Например: сгруппируй обращения по срочности, выдели договорённости, сроки и вопросы без ответа."
        ),
        "variables": [
            ("text", "Текст писем", "Собранная переписка по отправителям"),
            ("source_name", "Отправитель / папка", "Почтовый ящик или контакт"),
            ("date_range", "Период", "Даты переписки"),
            ("payload_instruction", "Фокус из задачи", "Условия и приоритеты задачи"),
        ],
    },
    "documents": {
        "role": "Ты — эксперт по анализу рабочих документов, таблиц и отчётов.",
        "input_label": "СОДЕРЖИМОЕ ДОКУМЕНТОВ",
        "placeholder": ("Например: извлеки ключевые условия, суммы, сроки, риски и расхождения по документам."),
        "variables": [
            ("text", "Текст документов", "Извлечённое содержимое файлов"),
            ("source_name", "Папка / документ", "Источник или название файла"),
            ("date_range", "Период", "Диапазон дат"),
            ("payload_instruction", "Указания задачи", "Конкретные вопросы к документам"),
        ],
    },
    "general": {
        "role": "Ты — универсальный аналитик данных и рабочих материалов.",
        "input_label": "МАТЕРИАЛЫ ДЛЯ АНАЛИЗА",
        "placeholder": ("Опиши простыми словами, что нужно проанализировать и в каком виде выдать вывод."),
        "variables": [
            ("text", "Входные данные", "Текст и материалы задачи"),
            ("source_name", "Источник", "Название источника"),
            ("date_range", "Период", "Диапазон дат"),
            ("payload_instruction", "Цели из задачи", "Дополнительные условия из задачи"),
        ],
    },
}

_EFFORT_INSTRUCTIONS: dict[str, str] = {
    "low": "Работай кратко и по делу: фиксируй только явные факты без лишних рассуждений.",
    "medium": "Сохраняй баланс полноты и краткости: делай чёткие, структурированные выводы.",
    "high": "Проведи глубокий разбор: проверяй нюансы, связи, причины и не упускай важные детали.",
}


def prompt_specs_for_ui() -> dict[str, dict[str, Any]]:
    """JSON-serializable per-task-type specs for the single-page scenario editor."""
    return {
        key: {
            "role": spec["role"],
            "placeholder": spec["placeholder"],
            "variables": [{"name": v[0], "label": v[1], "hint": v[2]} for v in spec["variables"]],
        }
        for key, spec in TASK_TYPE_PROMPT_SPECS.items()
    }


def _social_analysis_labels(analysis_types: list[str] | None) -> list[str]:
    by_value = AnalysisType.as_dict()
    labels: list[str] = []
    for raw in analysis_types or []:
        member = by_value.get(raw)
        labels.append(member.display_name if member else str(raw))
    return labels


def build_deterministic_prompt(
    *,
    name: str,
    description: str | None,
    task_type: str,
    user_prompt: str | None = None,
    analysis_types: list[str] | None = None,
    include_media: bool = True,
    thinking_effort: str = "medium",
) -> str:
    """Build a complete, readable, task-type-specific prompt without calling an LLM."""
    normalized_type = ScenarioTaskType.normalize(task_type)
    normalized_effort = ThinkingEffort.normalize(thinking_effort)
    spec = TASK_TYPE_PROMPT_SPECS[normalized_type]

    lines: list[str] = [spec["role"]]
    clean_name = (name or "").strip()
    clean_desc = (description or "").strip()
    clean_user = (user_prompt or "").strip()

    if clean_name:
        lines.append(f"Сценарий «{clean_name}».")
    if clean_desc:
        lines.append(f"Задача: {clean_desc}")
    if clean_user:
        lines.append(f"Инструкция пользователя: {clean_user}")

    if normalized_type == "social":
        labels = _social_analysis_labels(analysis_types)
        if labels:
            lines.append("Направления анализа: " + ", ".join(labels) + ".")
        lines.append("Площадка: {platform}. Источник: {source_name}. Период: {date_range}.")
    else:
        lines.append("Источник: {source_name}. Период: {date_range}.")

    if include_media:
        lines.append("Учитывай прикреплённые изображения и видео вместе с текстом.")
    else:
        lines.append("Анализируй только текстовое содержимое, не опираясь на медиавложения.")

    lines.append(_EFFORT_INSTRUCTIONS[normalized_effort])
    lines.append("{payload_instruction}")
    lines.append(f"\n{spec['input_label']}:\n{{text}}")
    return "\n".join(line for line in lines if line)


async def compose_scenario_prompt(
    *,
    name: str,
    description: str | None,
    task_type: str,
    user_prompt: str | None = None,
    analysis_types: list[str] | None = None,
    include_media: bool = True,
    thinking_effort: str = "medium",
    selected_model_id: int | None = None,
    use_llm: bool = True,
) -> tuple[str, bool]:
    """Compose the final `base_prompt` at save time if empty or lacking `{text}` placeholder.

    Hand-written prompts that already contain `{text}` are preserved verbatim.
    """
    clean_user = (user_prompt or "").strip()
    if clean_user and "{text}" in clean_user:
        return clean_user, False

    normalized_type = ScenarioTaskType.normalize(task_type)
    normalized_effort = ThinkingEffort.normalize(thinking_effort)

    if use_llm:
        synthesized = await _try_llm_compose(
            name=name,
            description=description,
            task_type=normalized_type,
            user_prompt=clean_user,
            analysis_types=analysis_types,
            include_media=include_media,
            thinking_effort=normalized_effort,
            selected_model_id=selected_model_id,
        )
        if synthesized:
            return synthesized, True

    return (
        build_deterministic_prompt(
            name=name,
            description=description,
            task_type=normalized_type,
            user_prompt=clean_user,
            analysis_types=analysis_types,
            include_media=include_media,
            thinking_effort=normalized_effort,
        ),
        False,
    )


async def _try_llm_compose(
    *,
    name: str,
    description: str | None,
    task_type: str,
    user_prompt: str,
    analysis_types: list[str] | None,
    include_media: bool,
    thinking_effort: str,
    selected_model_id: int | None,
) -> str | None:
    """Ask the selected model (with fallback) to synthesize one clean prompt."""
    from app.models.llm.llm_model import LLMModel
    from app.services.ai.llm_client import chat_with_fallback

    spec = TASK_TYPE_PROMPT_SPECS[task_type]
    allowed_vars = ", ".join(f"{{{v[0]}}}" for v in spec["variables"])
    labels = _social_analysis_labels(analysis_types) if task_type == "social" else []

    parts = [
        f"Тип задачи: {ScenarioTaskType(task_type).label}",
        f"Название сценария: {name.strip() or 'Без названия'}",
    ]
    if description and description.strip():
        parts.append(f"Описание: {description.strip()}")
    if user_prompt:
        parts.append(f"Пожелания пользователя: {user_prompt}")
    if labels:
        parts.append("Что анализировать: " + ", ".join(labels))
    parts.append("Медиафайлы: " + ("анализировать текст и медиа" if include_media else "только текст"))
    parts.append(f"Глубина анализа: {ThinkingEffort(thinking_effort).label} — {_EFFORT_INSTRUCTIONS[thinking_effort]}")
    parts.append(f"Обязательно включи плейсхолдер {{text}} для входных данных; можно использовать {allowed_vars}.")

    system_msg = (
        "Ты составляешь рабочий системный промпт для AI-агента на русском языке. "
        "Напиши один чёткий и понятный промпт без markdown-рамок, заголовков про JSON-схему и лишних пояснений. "
        "Промпт должен обязательно содержать {text}, учитывать тип задачи, глубину разбора и выбранные параметры."
    )
    preferred_model = None
    if isinstance(selected_model_id, int) and selected_model_id > 0:
        try:
            preferred_model = await LLMModel.objects.select_related("provider").get(id=selected_model_id)
        except Exception:
            preferred_model = None

    try:
        response = await chat_with_fallback(
            [
                {"role": "system", "content": system_msg},
                {"role": "user", "content": "\n".join(parts)},
            ],
            preferred_model=preferred_model,
            max_tokens=500,
            accounting_purpose="prompt_suggest",
        )
    except Exception:
        logger.debug("Save-time LLM prompt composition unavailable; using deterministic fallback", exc_info=True)
        return None

    content = ((response or {}).get("content") or "").strip()
    if not content:
        return None
    if "{text}" not in content:
        content = content.rstrip() + f"\n\n{spec['input_label']}:\n{{text}}"
    if "{payload_instruction}" not in content:
        content = content.rstrip() + "\n{payload_instruction}"
    return content
