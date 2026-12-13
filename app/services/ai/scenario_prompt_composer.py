"""Task-type-aware prompt composition and typed PromptVariable UI specs for scenarios."""

from __future__ import annotations

import logging
import re
from typing import Any

from app.types import AnalysisType, PromptVariable, ScenarioTaskType, ThinkingEffort

logger = logging.getLogger(__name__)


def clean_legacy_prompt(prompt: str | None, *, task_type: str = "social") -> tuple[str | None, list[str]]:
    """Extract inline `{var}` placeholders into `PromptVariable` keys and strip technical boilerplate.

    Leaves clean human-readable Russian instructions without `{text}`, `{content}`, or `{var}` clutter.
    """
    if not prompt or not prompt.strip():
        return None, []

    extracted = PromptVariable.extract_from_prompt(prompt, task_type=task_type)
    text = prompt.replace("\r\n", "\n").replace("\r", "\n")

    # Remove mechanical data-header + placeholder blocks (e.g. "КОНТЕНТ:\n{text}", "ВХОДНЫЕ ДАННЫЕ:\n{text}")
    text = re.sub(
        r"(?im)^[ \t]*(?:КОНТЕНТ|ВХОДНЫЕ ДАННЫЕ|МАТЕРИАЛЫ[^\n]*|ТЕКСТ(?:Ы ПОСТОВ)?|ПИСЬМА[^\n]*|ДОКУМЕНТЫ[^\n]*)"
        r"(?:\s*\([^)]*\))?[ \t]*:?[ \t]*\n?[ \t]*\{(?:text|content)\}[ \t]*\.?[ \t]*$",
        "",
        text,
    )
    # Remove inline trailing sentences solely referencing {text} or {total_comments}
    text = re.sub(r"\s*Тексты постов:\s*\{text\}\.?", "", text, flags=re.I)
    text = re.sub(r"\s*Количество комментариев\s*\{total_comments\}\.?", "", text, flags=re.I)
    # Smoothly clean inline prepositional phrases around placeholders
    text = re.sub(r"\s+в контенте из \{platform\}", " в публикациях", text, flags=re.I)
    text = re.sub(r"\s+контент из \{platform\}", " публикации", text, flags=re.I)
    text = re.sub(r"\s+из \{platform\}", "", text, flags=re.I)
    text = re.sub(r"\s+из источник[а]?\s*\{source_name\}", "", text, flags=re.I)
    text = re.sub(r"\s+за период\s*\{date_range\}", "", text, flags=re.I)
    text = re.sub(r"Проанализируй текст\s+\{text\}", "Проанализируй публикации", text, flags=re.I)
    # Strip any remaining known `{var}` or `{content}` tokens
    text = re.sub(
        r"\{(?:text|content|platform|source_name|source_type|date_range|total_posts|total_comments|total_reactions|payload_instruction)\}",
        "",
        text,
    )
    # Normalize punctuation/spacing artifacts left by placeholder removal
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"[ \t]+([.,:;!?])", r"\1", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    cleaned = text.strip()
    return (cleaned or None), extracted


TASK_TYPE_PROMPT_SPECS: dict[str, dict[str, Any]] = {
    "social": {
        "role": "Ты — аналитик публикаций и обсуждений в социальных сетях.",
        "input_label": "МАТЕРИАЛЫ ИЗ СОЦСЕТЕЙ",
        "placeholder": (
            "Опиши простыми словами, что нужно выявить в публикациях и комментариях "
            "(например: тональность отзывов, вопросы клиентов, упоминания бренда и активности авторов). "
            "Оставь пустым — агент сам составит инструкцию при сохранении."
        ),
    },
    "mail": {
        "role": "Ты — ассистент по разбору деловой переписки и обращений клиентов.",
        "input_label": "ПИСЬМА И СООБЩЕНИЯ",
        "placeholder": (
            "Например: сгруппируй обращения по срочности, выдели договорённости, сроки и вопросы без ответа."
        ),
    },
    "documents": {
        "role": "Ты — эксперт по анализу рабочих документов, таблиц и отчётов.",
        "input_label": "СОДЕРЖИМОЕ ДОКУМЕНТОВ",
        "placeholder": "Например: извлеки ключевые условия, суммы, сроки, риски и расхождения по документам.",
    },
    "general": {
        "role": "Ты — универсальный аналитик данных и рабочих материалов.",
        "input_label": "МАТЕРИАЛЫ ДЛЯ АНАЛИЗА",
        "placeholder": "Опиши простыми словами, что нужно проанализировать и в каком виде выдать вывод.",
    },
    "crm": {
        "role": "Ты — аналитик CRM: работаешь с контактами, сделками и задачами клиентов.",
        "input_label": "ДАННЫЕ ИЗ CRM",
        "placeholder": "Например: найди дубли контактов, устаревшие сделки или ближайшие дни рождения клиентов.",
    },
}

_EFFORT_INSTRUCTIONS: dict[str, str] = {
    "low": "Работай кратко и по делу: фиксируй только явные факты без лишних рассуждений.",
    "medium": "Сохраняй баланс полноты и краткости: делай чёткие, структурированные выводы.",
    "high": "Проведи глубокий разбор: проверяй нюансы, связи, причины и не упускай важные детали.",
}


def prompt_specs_for_ui() -> dict[str, dict[str, Any]]:
    """JSON-serializable per-task-type specs with typed Russian `PromptVariable` groups."""
    from app.services.ai.scenario_capabilities import task_type_focus_catalog

    focus_catalog = task_type_focus_catalog()
    specs: dict[str, dict[str, Any]] = {}
    for key, spec in TASK_TYPE_PROMPT_SPECS.items():
        vars_for_type = PromptVariable.for_task_type(key, include_auto=False)
        grouped: dict[str, dict[str, Any]] = {}
        flat_vars: list[dict[str, Any]] = []
        for member in vars_for_type:
            item = member.to_ui_dict(task_type=key)
            flat_vars.append(item)
            grp = grouped.setdefault(
                member.group,
                {"group": member.group, "label": member.group_label, "items": []},
            )
            grp["items"].append(item)
        specs[key] = {
            "role": spec["role"],
            "input_label": spec["input_label"],
            "placeholder": spec["placeholder"],
            "auto_variable": PromptVariable.TEXT.to_ui_dict(task_type=key),
            "variables": flat_vars,
            "variable_groups": list(grouped.values()),
            "default_variables": PromptVariable.default_for_task_type(key),
            "focus_options": focus_catalog.get(key, []),
        }
    return specs


def _social_analysis_labels(analysis_types: list[str] | None) -> list[str]:
    by_value = AnalysisType.as_dict()
    labels: list[str] = []
    for raw in analysis_types or []:
        member = by_value.get(raw)
        labels.append(member.display_name if member else str(raw))
    return labels


def _focus_labels(task_type: str, focus_options: list[str] | None) -> list[str]:
    from app.services.ai.scenario_capabilities import task_type_focus_catalog

    catalog = {item["value"]: item["label"] for item in task_type_focus_catalog().get(task_type, [])}
    return [catalog[v] for v in (focus_options or []) if v in catalog]


def build_deterministic_prompt(
    *,
    name: str,
    description: str | None,
    task_type: str,
    user_prompt: str | None = None,
    analysis_types: list[str] | None = None,
    focus_options: list[str] | None = None,
    include_media: bool = True,
    thinking_effort: str = "medium",
) -> str:
    """Build a clean, text-only task-type-specific prompt without `{var}` boilerplate.

    `PromptBuilder.get_prompt` automatically injects `{text}` and any selected
    `scope["prompt_variables"]` at execution time.
    """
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
        lines.append(f"Цель анализа: {clean_desc}")
    if clean_user:
        lines.append(f"Указания пользователя: {clean_user}")

    if normalized_type == "social":
        labels = _social_analysis_labels(analysis_types)
        if labels:
            lines.append("Направления анализа: " + ", ".join(labels) + ".")
    else:
        f_labels = _focus_labels(normalized_type, focus_options)
        if f_labels:
            lines.append("Ключевой фокус разбора: " + ", ".join(f_labels) + ".")

    if include_media:
        lines.append("Учитывай прикреплённые изображения и видео вместе с текстом.")
    else:
        lines.append("Анализируй только текстовое содержимое, не опираясь на медиавложения.")

    lines.append(_EFFORT_INSTRUCTIONS[normalized_effort])
    return "\n".join(line for line in lines if line)


async def compose_scenario_prompt(
    *,
    name: str,
    description: str | None,
    task_type: str,
    user_prompt: str | None = None,
    analysis_types: list[str] | None = None,
    focus_options: list[str] | None = None,
    include_media: bool = True,
    thinking_effort: str = "medium",
    selected_model_id: int | None = None,
    use_llm: bool = True,
) -> tuple[str, bool]:
    """Return user's clean prompt verbatim, or synthesize a clean text-only prompt when empty.

    `{text}` and selected `PromptVariable` placeholders are attached automatically at runtime
    by `PromptBuilder`, keeping the stored instruction clean and human-readable.
    """
    clean_user = (user_prompt or "").strip()
    if clean_user:
        return clean_user, False

    normalized_type = ScenarioTaskType.normalize(task_type)
    normalized_effort = ThinkingEffort.normalize(thinking_effort)

    if use_llm:
        synthesized = await _try_llm_compose(
            name=name,
            description=description,
            task_type=normalized_type,
            analysis_types=analysis_types,
            focus_options=focus_options,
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
            user_prompt=None,
            analysis_types=analysis_types,
            focus_options=focus_options,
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
    analysis_types: list[str] | None,
    focus_options: list[str] | None,
    include_media: bool,
    thinking_effort: str,
    selected_model_id: int | None,
) -> str | None:
    """Ask the selected model (with fallback) to synthesize one clean plain-text instruction."""
    from app.models.llm.llm_model import LLMModel
    from app.services.ai.llm_client import chat_with_fallback

    labels = (
        _social_analysis_labels(analysis_types) if task_type == "social" else _focus_labels(task_type, focus_options)
    )

    parts = [
        f"Тип задачи: {ScenarioTaskType(task_type).label}",
        f"Название сценария: {name.strip() or 'Без названия'}",
    ]
    if description and description.strip():
        parts.append(f"Описание: {description.strip()}")
    if labels:
        parts.append("Что анализировать: " + ", ".join(labels))
    parts.append("Медиафайлы: " + ("анализировать текст и медиа" if include_media else "только текст"))
    parts.append(f"Глубина анализа: {ThinkingEffort(thinking_effort).label} — {_EFFORT_INSTRUCTIONS[thinking_effort]}")

    system_msg = (
        "Ты составляешь понятную текстовую инструкцию для AI-агента на русском языке. "
        "Напиши чистый текст инструкции без фигурных скобок, технических переменных вроде {text} или {platform}, "
        "markdown-рамок и заголовков про JSON-схему — входные данные и метаданные платформа подставит автоматически."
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
            max_tokens=450,
            accounting_purpose="prompt_suggest",
        )
    except Exception:
        logger.debug("Save-time LLM prompt composition unavailable; using deterministic fallback", exc_info=True)
        return None

    content = ((response or {}).get("content") or "").strip()
    return content or None
