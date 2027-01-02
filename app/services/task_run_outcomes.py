"""Bounded, user-facing summary of a canonical TaskRun outcome.

Only statuses, counts, known provider actions and fixed codes cross this boundary. ``run.result`` also
holds artifacts and source details that belong to the permission-filtered
result surface, never to a progress card or a workspace notification.
"""

from __future__ import annotations

from typing import Any

# One fixed sentence per code the worker or admission can persist. The code is
# already bounded by ``task_run_admission._RESULT_CODES``; unknown values keep
# the generic failure text instead of leaking an arbitrary string.
CODE_MESSAGES: dict[str, tuple[str, str]] = {
    "source_busy": ("Источник уже обрабатывается", "Дождитесь окончания сбора или анализа и повторите запуск."),
    "vk_refresh_pending": ("Запуск пока не начат", "Повторите запуск через несколько секунд."),
    "reauth_required": (
        "Нужно заново подключить доступ к источнику",
        "Сохранённая авторизация истекла. Обновите подключение источника.",
    ),
    "task_authorization_lost": (
        "Потерян доступ к задаче или источнику",
        "Проверьте подключение и права, затем запустите снова.",
    ),
    "task_step_unavailable": (
        "Шаг сценария недоступен",
        "Один из шагов не выполнился. Откройте задачу и проверьте источники и подключения.",
    ),
    "task_execution_failed": (
        "Запуск завершился с ошибкой",
        "Откройте задачу, чтобы увидеть историю запуска и подробности.",
    ),
    "task_execution_refused": (
        "Запуск отклонён",
        "Проверьте настройки сценария и подключения задачи.",
    ),
    "task_outcome_unknown": (
        "Результат запуска не подтверждён",
        "Проверьте историю запуска перед повтором.",
    ),
    "task_checkpoint_limit": (
        "Слишком большой объём промежуточных данных",
        "Сократите окно сбора или число источников.",
    ),
    "task_cancelled": ("Запуск отменён", ""),
    "task_step_outcome_requires_review": (
        "Шаг требует проверки",
        "Предыдущая попытка могла выполнить шаг не полностью. Проверьте результат.",
    ),
    "resource_unavailable": (
        "Источник или подключение недоступны",
        "Обновите подключение в карточке задачи.",
    ),
    "payer_consent_required": (
        "Нужно подтверждение оплаты",
        "Подтвердите оплату запуска в карточке задачи.",
    ),
    "unsupported_execution_operation": ("Сценарий содержит неподдерживаемый шаг", ""),
    "unsupported_execution_effects": ("Сценарий содержит неподдерживаемые эффекты", ""),
    "invalid_execution_plan": ("Сценарий задачи некорректен", "Проверьте шаги сценария в редакторе задачи."),
    "correspondence_scope_unavailable": ("Почтовый аккаунт недоступен", "Обновите подключение почты."),
    "unsupported_capability": ("Возможность источника не поддерживается", ""),
    "read_only": ("Доступ только на чтение", ""),
    "select_resource": ("Не выбран источник или аккаунт", "Выберите источник в настройках задачи."),
    "installation_required": ("Требуется установка приложения", "Проверьте подключение платформы."),
    "plan_revision_unavailable": ("Сценарий задачи изменился", "Обновите страницу и запустите снова."),
    "plan_unavailable": ("Сценарий задачи недоступен", "Опубликуйте сценарий в карточке задачи."),
    "task_closed": ("Задача закрыта", "Откройте задачу заново, если работа ещё нужна."),
    "task_run_denied": ("Нет права на запуск", ""),
    "task_view_denied": ("Нет доступа к задаче", ""),
    "retry_unavailable": ("Повтор недоступен", "Обновите страницу и проверьте историю запусков."),
    "retry_requires_review": ("Сначала проверьте предыдущий запуск", "Откройте историю запусков задачи."),
    "run_not_active": ("Запуск уже завершён", "Остановка больше не требуется."),
    "run_unavailable": ("Запуск не найден", "Обновите страницу."),
    "request_key_conflict": ("Запуск уже был отправлен", "Обновите страницу перед новой попыткой."),
    "unsupported_execution_parameters": ("Параметры шага не поддерживаются", ""),
    "active_run": ("Предыдущий запуск ещё выполняется", "Дождитесь завершения или откройте историю запусков."),
    "invalid_form": ("Сессия формы устарела", "Обновите страницу и повторите запуск."),
}

_LIVE = {"pending", "running"}
CODE_MESSAGES["reauthorization_required"] = CODE_MESSAGES["reauth_required"]
_REAUTH = ("reauth_required", "reauthorization_required")
_CONNECTIONS = "/web/settings?tab=connections"
_MAIL = _CONNECTIONS + "#conn-ws-email"
_ACTIONS = {
    "vk": ("/connections/vk/authorize", "ВКонтакте"),
    "telegram": ("/web/settings/telegram-accounts", "Telegram"),
    "mailru_mail": (_MAIL, "Почты Mail.ru"),
    "yandex_mail": (_MAIL, "Яндекс Почты"),
    "gmail": (_MAIL, "Gmail"),
    "custom_mail": (_MAIL, "IMAP"),
    "mailru_cloud": (_CONNECTIONS + "#conn-ws-mailru_cloud", "Облака Mail.ru"),
    "google_drive": (_CONNECTIONS + "#conn-ws-google_drive", "Google Диска"),
    "yandex_disk": (_CONNECTIONS + "#conn-ws-yandex_disk", "Яндекс Диска"),
    "bitrix24": (_CONNECTIONS + "#conn-ws-bitrix24", "Битрикс24"),
}


def known_auth_provider(value: object) -> str | None:
    return value if isinstance(value, str) and value in _ACTIONS else None


def auth_reconnect(code: str | None, provider: str | None = None) -> dict[str, str] | None:
    """Only the failed connector can select an action. Old receipts have no provider."""
    if code in _REAUTH and (key := known_auth_provider(provider)):
        url, name = _ACTIONS[key]
        return {"auth_provider": key, "auth_url": url, "auth_label": f"Обновить подключение {name}"}
    if code in _REAUTH or code == "task_authorization_lost":
        return {"auth_url": _CONNECTIONS, "auth_label": "Перейти к подключениям"}
    return None


def _source_recovery(result):
    # Disk and CRM adapters can finish partially. Only their failed typed
    # coverage entries count, never the successful sources or free-form errors.
    steps = result.get("steps")
    providers = set()
    if isinstance(steps, dict):
        for step in steps.values():
            sources = step.get("sources") if isinstance(step, dict) else None
            if not isinstance(sources, list):
                continue
            for source in sources:
                if (
                    isinstance(source, dict)
                    and source.get("status") == "unavailable"
                    and source.get("error") in _REAUTH
                ):
                    providers.add(known_auth_provider(source.get("provider")))
    if not providers:
        return {}
    return auth_reconnect("reauth_required", providers.pop() if len(providers) == 1 else None)


def _steps(result: dict[str, Any]) -> tuple[int, int, int]:
    """(finished, unavailable, processed records) from the bounded step map."""
    raw = result.get("steps")
    if not isinstance(raw, dict):
        return 0, 0, 0
    finished = unavailable = processed = 0
    for item in raw.values():
        if not isinstance(item, dict):
            continue
        status = item.get("status")
        if status in {"done", "previewed"}:
            finished += 1
        elif status == "unavailable":
            unavailable += 1
        count = item.get("count")
        if type(count) is int and count > 0:
            processed += count
    return finished, unavailable, processed


def run_outcome(run: Any, *, own_run: bool = True) -> dict[str, Any]:
    """Status, fixed explanation and bounded counters for one TaskRun.

    Accepts any object with ``status`` and ``result`` (the ORM row or a receipt),
    so the same wording serves the live modal and the worker notification.
    """
    status = str(getattr(run, "status", "") or "")
    result = getattr(run, "result", None)
    result = result if isinstance(result, dict) else {}
    code = result.get("code") if isinstance(result.get("code"), str) else None
    reason = result.get("reason") if isinstance(result.get("reason"), str) else None
    coverage = result.get("coverage") if result.get("coverage") in {"complete", "partial"} else None
    finished, unavailable, processed = _steps(result)

    if status in _LIVE:
        title = "В очереди" if status == "pending" else "Выполняется"
        return {"tone": "live", "title": title, "message": "", "hint": "", "counts": []}

    if status == "skipped":
        message = "Предыдущий запуск ещё выполняется." if reason == "active_run" else "Запуск не выполнялся."
        return {"tone": "quiet", "title": "Пропущен", "message": message, "hint": "", "counts": []}

    if status == "cancelled":
        message = "Заменён новым ручным запуском." if reason == "superseded" else ""
        return {"tone": "quiet", "title": "Отменён", "message": message, "hint": "", "counts": []}

    if status == "done":
        title = "Выполнено частично" if coverage == "partial" else "Выполнено"
        tone = "warning" if coverage == "partial" else "ok"
        message = (
            "Часть источников или шагов отработала с ограничениями."
            if coverage == "partial"
            else "Все шаги сценария завершены."
        )
        counts = [{"label": "Шагов выполнено", "value": finished}]
        if processed:
            counts.append({"label": "Обработано записей", "value": processed})
        if unavailable:
            counts.append({"label": "Шагов с ограничениями", "value": unavailable})
        action = _source_recovery(result) if own_run and coverage == "partial" else {}
        return {"tone": tone, "title": title, "message": message, "hint": "", "counts": counts, **action}

    title, hint = CODE_MESSAGES.get(
        code or "",
        (
            "Запуск не выполнен" if status == "failed" else "Результат требует проверки",
            "Откройте задачу, чтобы увидеть подробности запуска.",
        ),
    )
    counts = []
    if finished:
        counts.append({"label": "Шагов выполнено", "value": finished})
    if unavailable:
        counts.append({"label": "Шагов с ограничениями", "value": unavailable})
    if processed:
        counts.append({"label": "Обработано записей", "value": processed})
    outcome = {
        "tone": "error" if status == "failed" else "warning",
        "title": title,
        "message": "Запуск завершился без подтверждённого результата." if status != "failed" else "",
        "hint": hint,
        "counts": counts,
    }
    if own_run:
        outcome.update(auth_reconnect(code, result.get("auth_provider")) or {})
        if code == "task_step_unavailable":
            outcome.update(_source_recovery(result))
    return outcome


def notification_summary(task_title: str, run: Any) -> tuple[str, str, str]:
    """(title, message, tone) for the workspace notification feed."""
    outcome = run_outcome(run)
    title = f"Задача «{task_title}»: {outcome['title']}"[:200]
    counters = "; ".join(f"{row['label']}: {row['value']}" for row in outcome["counts"])
    message = " ".join(part for part in (outcome["message"], outcome["hint"], counters) if part)[:1000]
    return title, message or outcome["title"], outcome["tone"]
