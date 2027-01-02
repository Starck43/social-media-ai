"""Natural-language scenario builder, 10 RU/CIS role templates, Skills, and export steps (P23-T54).

Invariants:
- Pure read-only draft parsing (`parse_nl_scenario_draft`) never mutates saved scenarios.
- Every generated or template-based 5-step draft maps cleanly onto canonical `AgentScenario`
  fields without inventing parallel scenario tables.
- External write actions (`draft_reply`, `external_notify`, `create_task`) ALWAYS enforce
  `require_hitl = True` and never auto-activate external writes on save.
- Unconnected services are clearly flagged with safe internal connect URLs (`/sources`).
"""

from __future__ import annotations

import re
from typing import Any

MAX_PROMPT_LENGTH = 1000
MAX_NAME_LENGTH = 120
MAX_INSTRUCTION_LENGTH = 2000

CONNECTOR_META: dict[str, dict[str, str]] = {
    "telegram": {"label": "Telegram", "connect_href": "/sources?platform=telegram"},
    "vk": {"label": "ВКонтакте", "connect_href": "/sources?platform=vk"},
    "max": {"label": "MAX", "connect_href": "/sources?platform=max"},
    "email": {"label": "Яндекс.Почта / Gmail", "connect_href": "/sources?platform=email"},
    "yandex_disk": {"label": "Яндекс.Диск", "connect_href": "/sources?platform=yandex_disk"},
    "google_calendar": {"label": "Google Календарь", "connect_href": "/sources?platform=google_calendar"},
    "yandex_calendar": {"label": "Яндекс.Календарь", "connect_href": "/sources?platform=yandex_calendar"},
    "onec": {"label": "1С", "connect_href": "/sources?platform=onec"},
    "local_disk": {"label": "Локальный диск", "connect_href": "/web/files"},
}

TRIGGER_OPTIONS: tuple[tuple[str, str, str], ...] = (
    ("daily_0900", "Ежедневно в 09:00", "Утренний регламентный запуск"),
    ("hourly", "Каждый час", "Оперативный мониторинг входящих"),
    ("on_incoming", "При новом сообщении / файле", "Событийный запуск по потоку"),
    ("weekly_mon", "По понедельникам в 09:00", "Еженедельная сводка и отчёт"),
    ("manual", "Вручную по запросу", "Запуск кнопкой или через агента"),
)
TRIGGER_LABELS: dict[str, str] = {k: lbl for k, lbl, _ in TRIGGER_OPTIONS}

ACTION_OPTIONS: tuple[tuple[str, str, str], ...] = (
    ("today_brief", "Вывести в «Сегодня» и дайджест", "Только чтение и уведомление внутри сервиса"),
    ("draft_reply", "Подготовить черновик ответа (HITL)", "Внешняя отправка только после подтверждения"),
    ("create_task", "Создать задачу и назначить срок (HITL)", "Постановка задачи после проверки"),
    ("external_notify", "Отправить сводку в Telegram / почту (HITL)", "Внешняя рассылка только после подтверждения"),
)
ACTION_LABELS: dict[str, str] = {k: lbl for k, lbl, _ in ACTION_OPTIONS}
EXTERNAL_WRITE_ACTIONS = frozenset({"draft_reply", "create_task", "external_notify"})

EXPORT_FORMAT_OPTIONS: tuple[tuple[str, str, str], ...] = (
    ("none", "Без файла отчёта", "Результат остаётся на экране и в дайджесте"),
    ("docx", "Word (.docx)", "Текстовый отчёт через встроенный экспорт документов"),
    ("xlsx", "Excel (.xlsx)", "Таблица сверок через встроенный экспорт книг"),
    ("pdf", "PDF (.pdf)", "Готовый отчёт для руководства"),
)
EXPORT_FORMAT_LABELS: dict[str, str] = {k: lbl for k, lbl, _ in EXPORT_FORMAT_OPTIONS}

WORKSPACE_SKILLS: tuple[dict[str, str], ...] = (
    {
        "key": "price_deviation_check",
        "label": "Сверка отклонений цены",
        "hint": "Сравнивает суммы в счетах и прайсах, выделяя рост выше порога",
    },
    {
        "key": "contract_clause_citation",
        "label": "Проверка пунктов договора с цитатами",
        "hint": "Фиксирует рисковые условия со ссылкой на конкретный пункт",
    },
    {
        "key": "hitl_reply_draft",
        "label": "Черновик ответа на согласование",
        "hint": "Формирует вежливый деловой черновик для очереди HITL",
    },
    {
        "key": "negative_sentiment_alert",
        "label": "Детектор негатива и эскалация",
        "hint": "Выявляет жалобы, срывы сроков и критичные обращения",
    },
    {
        "key": "structured_report_export",
        "label": "Структурированный отчёт (Word/Excel/PDF)",
        "hint": "Собирает итоги по шаблону документа или таблицы",
    },
)
VALID_SKILL_KEYS = frozenset(item["key"] for item in WORKSPACE_SKILLS)

# 10 ready RU/CIS business role templates mapped to canonical ScenarioTaskType and connectors
ROLE_SCENARIO_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "slug": "procurement_invoice_control",
        "role": "Закупки",
        "name": "Контроль счетов и отклонений цен",
        "description": "Сверяет входящие счета из почты и Telegram с 1С и готовит претензию при росте цены.",
        "task_type": "documents",
        "trigger": "daily_0900",
        "sources": ["email", "telegram", "onec"],
        "skills": ["price_deviation_check", "hitl_reply_draft", "structured_report_export"],
        "action": "draft_reply",
        "export_format": "xlsx",
        "require_hitl": True,
        "instruction": "Проверить входящие счета и спецификации, выявить отклонения цены выше 5% относительно 1С, подготовить таблицу расхождений и черновик запроса поставщику.",
    },
    {
        "slug": "sales_lead_triage",
        "role": "Продажи",
        "name": "Разбор входящих лидов и запросов КП",
        "description": "Собирает горячие заявки из почты, Telegram и ВК, выделяет бюджет и готовит черновик ответа.",
        "task_type": "mail",
        "trigger": "hourly",
        "sources": ["email", "telegram", "vk"],
        "skills": ["hitl_reply_draft"],
        "action": "draft_reply",
        "export_format": "none",
        "require_hitl": True,
        "instruction": "Выделить входящие заявки с намерением покупки, зафиксировать контакты, продукт и срочность, подготовить краткий черновик первого ответа.",
    },
    {
        "slug": "legal_contract_review",
        "role": "Юрист",
        "name": "Проверка договоров и правок контрагентов",
        "description": "Анализирует новые версии договоров с Яндекс.Диска и локальной папки, подсвечивает риски.",
        "task_type": "documents",
        "trigger": "on_incoming",
        "sources": ["yandex_disk", "local_disk", "email"],
        "skills": ["contract_clause_citation", "structured_report_export"],
        "action": "today_brief",
        "export_format": "docx",
        "require_hitl": True,
        "instruction": "Проверить новые договоры и допсоглашения на одностороннее изменение цены, штрафы и сроки оплаты; вывести риски с цитатами пунктов.",
    },
    {
        "slug": "finance_payment_limits",
        "role": "Финансы",
        "name": "Реестр оплат и контроль лимитов",
        "description": "Проверяет счета на оплату из 1С и почты на превышение лимита согласования.",
        "task_type": "documents",
        "trigger": "daily_0900",
        "sources": ["onec", "email", "yandex_disk"],
        "skills": ["price_deviation_check", "structured_report_export"],
        "action": "today_brief",
        "export_format": "xlsx",
        "require_hitl": True,
        "instruction": "Собрать ожидающие оплаты счета, отметить суммы выше порога согласования и сформировать сводный реестр в Excel.",
    },
    {
        "slug": "support_negative_escalation",
        "role": "Поддержка",
        "name": "Эскалация жалоб и негатива в каналах",
        "description": "Отслеживает жалобы и негативные упоминания в ВК, Telegram и MAX, формирует черновик ответа.",
        "task_type": "social",
        "trigger": "hourly",
        "sources": ["vk", "telegram", "max"],
        "skills": ["negative_sentiment_alert", "hitl_reply_draft"],
        "action": "draft_reply",
        "export_format": "none",
        "require_hitl": True,
        "instruction": "Находить обращения с негативной тональностью и жалобами на сервис, классифицировать критичность и готовить черновик ответа для оператора.",
    },
    {
        "slug": "ceo_morning_digest",
        "role": "Руководитель",
        "name": "Утренний управленческий дайджест",
        "description": "Собирает ключевые события из Telegram, почты и календаря в краткий утренний PDF-отчёт.",
        "task_type": "general",
        "trigger": "daily_0900",
        "sources": ["telegram", "email", "yandex_calendar"],
        "skills": ["structured_report_export"],
        "action": "today_brief",
        "export_format": "pdf",
        "require_hitl": True,
        "instruction": "Собрать главные риски, ключевые встречи и нерешённые вопросы за последние 24 часа в краткую сводку для руководителя.",
    },
    {
        "slug": "hr_candidate_screening",
        "role": "HR",
        "name": "Первичный разбор откликов и резюме",
        "description": "Оценивает отклики из почты и резюме с Яндекс.Диска по критериям вакансии и предлагает слоты.",
        "task_type": "mail",
        "trigger": "daily_0900",
        "sources": ["email", "yandex_disk", "google_calendar"],
        "skills": ["hitl_reply_draft", "structured_report_export"],
        "action": "draft_reply",
        "export_format": "docx",
        "require_hitl": True,
        "instruction": "Сопоставить резюме с требованиями вакансии, выделить сильных кандидатов и подготовить черновик приглашения на интервью.",
    },
    {
        "slug": "marketing_competitor_watch",
        "role": "Маркетинг",
        "name": "Мониторинг акций и публикаций конкурентов",
        "description": "Анализирует каналы конкурентов в ВК, Telegram и MAX и собирает еженедельный PDF-обзор.",
        "task_type": "social",
        "trigger": "weekly_mon",
        "sources": ["vk", "telegram", "max"],
        "skills": ["structured_report_export"],
        "action": "today_brief",
        "export_format": "pdf",
        "require_hitl": True,
        "instruction": "Отслеживать новые акции, офферы и реакцию аудитории у конкурентов, сводя тренды в еженедельный обзор.",
    },
    {
        "slug": "logistics_delivery_alerts",
        "role": "Логистика",
        "name": "Контроль задержек и срывов отгрузок",
        "description": "Находит сообщения о переносах поставок в Telegram и почте, сверяя статусы с 1С.",
        "task_type": "mail",
        "trigger": "hourly",
        "sources": ["telegram", "email", "onec"],
        "skills": ["negative_sentiment_alert", "structured_report_export"],
        "action": "create_task",
        "export_format": "xlsx",
        "require_hitl": True,
        "instruction": "Выявлять уведомления о задержке отгрузок и расхождениях накладных, формировать задачу на ответственного логиста и реестр рисков.",
    },
    {
        "slug": "account_manager_renewal",
        "role": "Аккаунт-менеджер",
        "name": "Контроль продлений и важных встреч",
        "description": "Отслеживает переписку по ключевым клиентам и готовит сводку перед встречей.",
        "task_type": "mail",
        "trigger": "weekly_mon",
        "sources": ["email", "telegram", "yandex_calendar"],
        "skills": ["hitl_reply_draft", "structured_report_export"],
        "action": "draft_reply",
        "export_format": "docx",
        "require_hitl": True,
        "instruction": "Собрать последние договорённости и открытые вопросы по ключевым клиентам перед встречей и подготовить черновик письма с повесткой.",
    },
)
ROLE_TEMPLATE_BY_SLUG: dict[str, dict[str, Any]] = {t["slug"]: t for t in ROLE_SCENARIO_TEMPLATES}


def _connector_status_for(key: str, connected_keys: set[str]) -> dict[str, Any]:
    meta = CONNECTOR_META.get(key, {"label": key, "connect_href": "/sources"})
    connected = key in connected_keys
    return {
        "key": key,
        "label": meta["label"],
        "connected": connected,
        "status_label": "Подключён" if connected else "Не подключён",
        "connect_href": meta["connect_href"],
    }


def list_role_templates_with_status(connected_keys: set[str] | None = None) -> list[dict[str, Any]]:
    """Return all 10 RU/CIS role templates annotated with live workspace connector status."""
    connected = set(connected_keys or ())
    items: list[dict[str, Any]] = []
    for tpl in ROLE_SCENARIO_TEMPLATES:
        sources = [_connector_status_for(k, connected) for k in tpl["sources"]]
        missing = [s for s in sources if not s["connected"]]
        items.append(
            {
                **tpl,
                "trigger_label": TRIGGER_LABELS.get(tpl["trigger"], tpl["trigger"]),
                "action_label": ACTION_LABELS.get(tpl["action"], tpl["action"]),
                "export_label": EXPORT_FORMAT_LABELS.get(tpl["export_format"], tpl["export_format"]),
                "source_statuses": sources,
                "missing_count": len(missing),
                "all_connected": len(missing) == 0,
            }
        )
    return items


def _detect_trigger(text: str) -> str:
    low = text.casefold()
    if any(w in low for w in ("каждый час", "ежечас", "раз в час")):
        return "hourly"
    if any(w in low for w in ("понедельник", "еженедель", "раз в неделю")):
        return "weekly_mon"
    if any(w in low for w in ("при новом", "по входящ", "как только", "при поступлен")):
        return "on_incoming"
    if any(w in low for w in ("вручную", "по кнопке", "по запросу")):
        return "manual"
    return "daily_0900"


def _detect_sources(text: str) -> list[str]:
    low = text.casefold()
    found: list[str] = []
    patterns = (
        ("telegram", ("telegram", "телеграм", "тг")),
        ("vk", ("vk", "вк", "вконтакте")),
        ("max", ("max", "макс")),
        ("email", ("почт", "письм", "gmail", "яндекс.почт", "email", "e-mail")),
        ("yandex_disk", ("яндекс.диск", "яндекс диск", "диск")),
        ("google_calendar", ("google календар", "гугл календар")),
        ("yandex_calendar", ("яндекс.календар", "календар", "встреч")),
        ("onec", ("1с", "1c", "счет", "счёт", "накладн", "остатк")),
        ("local_disk", ("локальн", "папк", "договор")),
    )
    for key, words in patterns:
        if any(w in low for w in words):
            found.append(key)
    return found or ["email", "telegram"]


def _detect_export_format(text: str) -> str:
    low = text.casefold()
    if any(w in low for w in ("excel", "xlsx", "таблиц", "эксел")):
        return "xlsx"
    if any(w in low for w in ("word", "docx", "ворд")):
        return "docx"
    if any(w in low for w in ("pdf", "пдф")):
        return "pdf"
    return "none"


def _detect_action(text: str) -> str:
    low = text.casefold()
    if any(w in low for w in ("черновик", "ответ", "претенз", "письмо поставщику", "написать клиент")):
        return "draft_reply"
    if any(w in low for w in ("задач", "поручен", "назнач")):
        return "create_task"
    if any(w in low for w in ("отправить в telegram", "присылать в телеграм", "рассылк")):
        return "external_notify"
    return "today_brief"


def _detect_task_type(text: str, sources: list[str]) -> str:
    low = text.casefold()
    if any(w in low for w in ("договор", "счёт", "счет", "файл", "документ", "1с", "1c")):
        return "documents"
    if any(w in low for w in ("пост", "комментар", "соцсет", "конкурент", "вк", "негатив")):
        return "social"
    if "email" in sources or any(w in low for w in ("письм", "почт", "переписк", "лид", "заявк")):
        return "mail"
    return "general"


def _detect_skills(text: str, action: str, export_format: str) -> list[str]:
    low = text.casefold()
    skills: list[str] = []
    if any(w in low for w in ("цен", "счёт", "счет", "прайс", "лимит", "сумм")):
        skills.append("price_deviation_check")
    if any(w in low for w in ("договор", "пункт", "юрист", "риск", "цитат")):
        skills.append("contract_clause_citation")
    if action == "draft_reply" or "черновик" in low:
        skills.append("hitl_reply_draft")
    if any(w in low for w in ("негатив", "жалоб", "срыв", "задержк", "срочн")):
        skills.append("negative_sentiment_alert")
    if export_format != "none":
        skills.append("structured_report_export")
    return skills or ["hitl_reply_draft"]


def build_five_step_preview(
    *,
    name: str,
    description: str,
    task_type: str,
    trigger: str,
    sources: list[str],
    skills: list[str],
    instruction: str,
    action: str,
    export_format: str,
    require_hitl: bool = True,
    connected_keys: set[str] | None = None,
    template_slug: str = "",
) -> dict[str, Any]:
    """Assemble the canonical 5-step vertical preview structure (never writes DB)."""
    connected = set(connected_keys or ())
    clean_sources = [k for k in sources if k in CONNECTOR_META] or ["email"]
    source_statuses = [_connector_status_for(k, connected) for k in clean_sources]
    missing_sources = [s for s in source_statuses if not s["connected"]]
    clean_skills = [k for k in skills if k in VALID_SKILL_KEYS]
    enforced_hitl = True if action in EXTERNAL_WRITE_ACTIONS else bool(require_hitl)
    export_lbl = EXPORT_FORMAT_LABELS.get(export_format, EXPORT_FORMAT_LABELS["none"])
    action_lbl = ACTION_LABELS.get(action, ACTION_LABELS["today_brief"])
    trigger_lbl = TRIGGER_LABELS.get(trigger, TRIGGER_LABELS["daily_0900"])
    skill_labels = [s["label"] for s in WORKSPACE_SKILLS if s["key"] in clean_skills]

    steps = [
        {
            "index": 1,
            "kind": "trigger",
            "label": "1. Триггер запуска",
            "summary": trigger_lbl,
            "value": trigger,
        },
        {
            "index": 2,
            "kind": "sources",
            "label": "2. Сбор источников",
            "summary": ", ".join(s["label"] for s in source_statuses)
            + (f" (нужно подключить: {len(missing_sources)})" if missing_sources else " (все подключены)"),
            "items": source_statuses,
        },
        {
            "index": 3,
            "kind": "analysis",
            "label": "3. AI-анализ и навыки",
            "summary": (
                f"Навыки: {', '.join(skill_labels)}" if skill_labels else "Базовый анализ по инструкции"
            ),
            "instruction": instruction,
            "skills": clean_skills,
        },
        {
            "index": 4,
            "kind": "hitl",
            "label": "4. Проверка человеком (HITL)",
            "summary": (
                "Обязательное подтверждение перед внешним действием (нельзя отключить для записей)"
                if action in EXTERNAL_WRITE_ACTIONS
                else ("Включено ручное подтверждение" if enforced_hitl else "Информационная сводка без внешних действий")
            ),
            "require_hitl": enforced_hitl,
            "locked": action in EXTERNAL_WRITE_ACTIONS,
        },
        {
            "index": 5,
            "kind": "action",
            "label": "5. Действие и экспорт",
            "summary": action_lbl + (f" + экспорт {export_lbl}" if export_format != "none" else ""),
            "action": action,
            "export_format": export_format,
        },
    ]

    return {
        "template_slug": template_slug,
        "name": name[:MAX_NAME_LENGTH],
        "description": description[:400],
        "task_type": task_type if task_type in ("social", "mail", "documents", "general") else "general",
        "trigger": trigger,
        "sources": clean_sources,
        "source_statuses": source_statuses,
        "missing_sources": missing_sources,
        "skills": clean_skills,
        "instruction": instruction[:MAX_INSTRUCTION_LENGTH],
        "action": action,
        "export_format": export_format,
        "require_hitl": enforced_hitl,
        "hitl_locked": action in EXTERNAL_WRITE_ACTIONS,
        "steps": steps,
    }


def parse_nl_scenario_draft(
    *,
    prompt: str = "",
    template_slug: str = "",
    connected_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Build an editable 5-step scenario preview from Russian NL text or one of 10 role templates."""
    slug = str(template_slug or "").strip().lower()
    if slug:
        tpl = ROLE_TEMPLATE_BY_SLUG.get(slug)
        if tpl is None:
            raise ValueError(f"Неизвестный ролевой шаблон: {slug}")
        return build_five_step_preview(
            name=tpl["name"],
            description=tpl["description"],
            task_type=tpl["task_type"],
            trigger=tpl["trigger"],
            sources=list(tpl["sources"]),
            skills=list(tpl["skills"]),
            instruction=tpl["instruction"],
            action=tpl["action"],
            export_format=tpl["export_format"],
            require_hitl=bool(tpl.get("require_hitl", True)),
            connected_keys=connected_keys,
            template_slug=slug,
        )

    clean_prompt = re.sub(r"\s+", " ", str(prompt or "").strip())
    if not clean_prompt:
        raise ValueError("Опишите сценарий словами или выберите ролевой шаблон")
    if len(clean_prompt) > MAX_PROMPT_LENGTH:
        raise ValueError(f"Описание сценария не должно превышать {MAX_PROMPT_LENGTH} символов")

    trigger = _detect_trigger(clean_prompt)
    sources = _detect_sources(clean_prompt)
    export_format = _detect_export_format(clean_prompt)
    action = _detect_action(clean_prompt)
    task_type = _detect_task_type(clean_prompt, sources)
    skills = _detect_skills(clean_prompt, action, export_format)

    first_clause = re.split(r"[.!?\n]", clean_prompt, maxsplit=1)[0].strip()
    auto_name = (first_clause[:72].rstrip(",;:") + ("…" if len(first_clause) > 72 else "")) or "Сценарий по описанию"

    return build_five_step_preview(
        name=auto_name,
        description=f"Сформировано из описания: {clean_prompt[:200]}",
        task_type=task_type,
        trigger=trigger,
        sources=sources,
        skills=skills,
        instruction=clean_prompt,
        action=action,
        export_format=export_format,
        require_hitl=True,
        connected_keys=connected_keys,
        template_slug="",
    )


def build_canonical_scenario_payload(
    *,
    name: str,
    description: str = "",
    task_type: str = "general",
    trigger: str = "daily_0900",
    sources: list[str] | None = None,
    skills: list[str] | None = None,
    instruction: str = "",
    action: str = "today_brief",
    export_format: str = "none",
    require_hitl: bool = True,
    template_slug: str = "",
) -> dict[str, Any]:
    """Validate edited 5-step fields and map cleanly to canonical AgentScenario creation args."""
    clean_name = re.sub(r"\s+", " ", str(name or "").strip())
    if not clean_name:
        raise ValueError("Укажите название сценария")
    if len(clean_name) > MAX_NAME_LENGTH:
        raise ValueError(f"Название сценария не должно превышать {MAX_NAME_LENGTH} символов")

    clean_task_type = str(task_type or "general").strip().lower()
    if clean_task_type not in ("social", "mail", "documents", "general"):
        clean_task_type = "general"

    clean_trigger = str(trigger or "daily_0900").strip().lower()
    if clean_trigger not in TRIGGER_LABELS:
        raise ValueError("Неизвестный тип триггера")

    clean_action = str(action or "today_brief").strip().lower()
    if clean_action not in ACTION_LABELS:
        raise ValueError("Неизвестное действие сценария")

    clean_export = str(export_format or "none").strip().lower()
    if clean_export not in EXPORT_FORMAT_LABELS:
        raise ValueError("Неизвестный формат экспорта отчёта")

    clean_sources = [str(s).strip().lower() for s in (sources or []) if str(s).strip().lower() in CONNECTOR_META]
    if not clean_sources:
        raise ValueError("Выберите хотя бы один источник данных для шага 2")

    clean_skills = [str(s).strip().lower() for s in (skills or []) if str(s).strip().lower() in VALID_SKILL_KEYS]
    clean_instruction = re.sub(r"\s+", " ", str(instruction or "").strip())
    if not clean_instruction:
        raise ValueError("Укажите инструкцию анализа для шага 3")
    if len(clean_instruction) > MAX_INSTRUCTION_LENGTH:
        raise ValueError(f"Инструкция не должна превышать {MAX_INSTRUCTION_LENGTH} символов")

    # Safety invariant: external write actions ALWAYS enforce HITL confirmation and never auto-send.
    enforced_hitl = True if clean_action in EXTERNAL_WRITE_ACTIONS else bool(require_hitl)
    analysis_types = ["sentiment", "topics", "intent"] if clean_task_type == "social" else []
    content_types = ["text", "image"] if clean_task_type in ("social", "documents") else ["text"]

    preview = build_five_step_preview(
        name=clean_name,
        description=str(description or "").strip(),
        task_type=clean_task_type,
        trigger=clean_trigger,
        sources=clean_sources,
        skills=clean_skills,
        instruction=clean_instruction,
        action=clean_action,
        export_format=clean_export,
        require_hitl=enforced_hitl,
        template_slug=template_slug,
    )

    scope = {
        "nl_builder": {
            "version": 1,
            "template_slug": template_slug or None,
            "trigger": clean_trigger,
            "sources": clean_sources,
            "skills": clean_skills,
            "action": clean_action,
            "export_format": clean_export,
            "require_hitl": enforced_hitl,
            "auto_external_write": False,
            "steps": preview["steps"],
        },
        "report_export": {
            "enabled": clean_export != "none",
            "format": clean_export,
        },
        "hitl_policy": {
            "require_confirmation": enforced_hitl,
            "allow_auto_external_write": False,
        },
    }

    return {
        "name": clean_name,
        "description": str(description or "").strip()[:400] or f"5-шаговый сценарий: {TRIGGER_LABELS[clean_trigger]}",
        "task_type": clean_task_type,
        "thinking_effort": "medium",
        "analysis_types": analysis_types,
        "content_types": content_types,
        "scope": scope,
        "base_prompt": clean_instruction,
        "is_active": True,
        "auto_external_write": False,
        "require_hitl": enforced_hitl,
    }


def build_scenarios_dock_context(
    *,
    template_count: int = 10,
    missing_connectors: int = 0,
) -> dict[str, Any]:
    """Build contextual quick commands for the floating Ask Agent dock on Scenarios."""
    return {
        "title": "Сценарии и шаблоны",
        "context_type": "page",
        "context_id": "scenarios",
        "page_context": "scenarios",
        "boundary": "cloud",
        "summary": f"Конструктор словами · {template_count} ролевых шаблонов"
        + (f" · неподключённых сервисов: {missing_connectors}" if missing_connectors else ""),
        "suggestions": [
            {
                "label": "Собрать сценарий словами",
                "prompt": "Помоги составить 5-шаговый сценарий словами: выбери триггер, источники, навыки, проверку HITL и формат отчёта. Ничего не сохраняй без моего подтверждения.",
            },
            {
                "label": "Подобрать ролевой шаблон",
                "prompt": "Подбери подходящий шаблон из 10 ролевых сценариев (закупки, продажи, юрист, финансы, поддержка, руководитель) под мои подключённые сервисы.",
            },
            {
                "label": "Добавить экспорт в Word / Excel / PDF",
                "prompt": "Какие шаги нужно добавить в сценарий, чтобы он регулярно формировал отчёт в Excel или PDF без автоматической отправки наружу?",
            },
        ],
    }
