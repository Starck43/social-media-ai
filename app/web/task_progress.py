"""Canonical task-run phases and shared current-attempt readers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.jobs.progress import read_snapshot
from app.jobs.progress_metrics import count

PROGRESS_HEARTBEAT_MAX_AGE = timedelta(seconds=90)


def progress_heartbeat_fresh(job, *, now=None) -> bool:
    """Whether a live job has a recent worker heartbeat.

    Terminal jobs keep their persisted result available for diagnosis. Only a
    running job needs a fresh heartbeat before its snapshot can be presented as
    current progress. Naive, future, or missing timestamps fail closed.
    """
    if job is None or getattr(job, "status", None) != "running":
        return True
    heartbeat = getattr(job, "locked_at", None)
    if not isinstance(heartbeat, datetime) or heartbeat.tzinfo is None:
        return False
    current = now if now is not None else datetime.now(timezone.utc)
    if not isinstance(current, datetime) or current.tzinfo is None:
        return False
    age = current.astimezone(timezone.utc) - heartbeat.astimezone(timezone.utc)
    return timedelta(0) <= age <= PROGRESS_HEARTBEAT_MAX_AGE


def current_attempt_snapshot(job):
    """Read only the snapshot belonging to this Job's current attempt."""
    if job is None or not progress_heartbeat_fresh(job):
        return None
    result = getattr(job, "result", None)
    result = result if isinstance(result, dict) else {}
    return read_snapshot(result, getattr(job, "attempts", None))


CANONICAL_STATUS_LABELS = {
    "pending": "В очереди",
    "running": "Выполняется",
    "done": "Выполнено",
    "failed": "Ошибка",
    "cancelled": "Отменён",
    "unknown": "Результат требует проверки",
    "skipped": "Пропущен: предыдущий запуск ещё выполняется",
}


def run_waiting_reason(run, job=None, *, now=None):
    """Only observed queue facts; never infer that a worker is stopped from silence."""
    current = now or datetime.now(timezone.utc)
    if run.status == "skipped":
        return "Эта попытка пропущена: предыдущий запуск ещё не завершён. Откройте задачу и проверьте его состояние."
    if run.status == "cancelled" and (run.result or {}).get("reason") == "superseded":
        return "Отменён: заменён новым ручным запуском."
    if run.status == "unknown":
        return "Результат предыдущей попытки не подтверждён. Перед повтором требуется проверить её результат."
    if run.status != "pending":
        return ""
    if job is None:
        return "Запуск ожидает обработки, но запись обработчика недоступна. Обновите страницу или обратитесь к администратору."
    if getattr(job, "attempts", 0) or getattr(job, "started_at", None) is not None:
        return "Обработчик уже начинал выполнение и ожидает повторной попытки. Автоматическую попытку нельзя безопасно заменить новым запуском."
    if job.run_at > current:
        return "Запуск поставлен в очередь на назначенное время."
    return "Запуск в очереди: обработчик ещё не принял его. При длительном ожидании проверьте работу обработчика; можно повторить запуск вручную."


def _step_error_note(detail: str) -> str:
    """Brief, truthful one-line cause for a failed phase (bounded codes only)."""
    text = detail.lower()
    if "authorization" in text:
        return "Ошибка: VK отклонил личный токен"
    if "connection_expired" in text or "token_expired" in text:
        return "Ошибка: VK-токен истёк, нужно переподключить"
    if "revoked" in text:
        return "Ошибка: VK-подключение отозвано"
    if "credential_unavailable" in text:
        return "Ошибка: VK-токен недоступен"
    if "vk_access" in text or "vk_selected" in text:
        return "Ошибка: нет доступа к VK"
    if "analysis_unavailable" in text:
        return "Ошибка: анализ не выполнен"
    if "upstream_unavailable" in text:
        return "Ошибка: нет данных предыдущего этапа"
    if "social_collection_unavailable" in text:
        return "Ошибка: сбор данных недоступен"
    if "permission" in text:
        return "Ошибка: нет прав на выполнение этапа"
    return f"Ошибка: {detail[:80]}"


_COVERAGE_REASON_TEXT = {
    "media_uncovered": "не все вложения проанализированы",
    "text_sampled": "текст проанализирован по выборке",
    "audio_unanalysed": "аудио не анализируется",
}


def canonical_run_progress(run, job=None):
    """Use the run's pinned steps, never the task's subsequently edited plan."""
    import json

    from app.core.pii import PIIError, decrypt_pii

    result = run.result or {}
    label = CANONICAL_STATUS_LABELS.get(run.status, "Статус уточняется")
    if run.status == "done" and result.get("coverage") == "partial":
        label = "Выполнено частично"
    view = {
        "run_id": run.id,
        "status": run.status,
        "status_label": label,
        "effective_at": run.effective_at,
        "scheduled": run.trigger_id is not None,
        "waiting_reason": run_waiting_reason(run, job),
        "phases": [],
        "live": run.status in {"pending", "running"},
    }
    try:
        snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
        plan = snapshot["plan"]
        steps = plan["steps"]
    except (PIIError, ValueError, TypeError, KeyError):
        return view
    social = any(step.get("operation", "").startswith("social.") for step in steps)
    groups = []
    if social:
        groups.append(
            (
                "collection",
                "Сбор данных",
                [s for s in steps if s["operation"] in {"social.collect", "social.cached", "social.read_posts"}],
            )
        )
        analysis = [s for s in steps if s["operation"] in {"social.analyze", "social.analyze_posts"}]
        if analysis:
            groups.append(("analysis", "Анализ полученных данных", analysis))
    else:
        groups.append(("execution", "Выполнение сценария", steps))
    first_unfinished = True
    outcomes = result.get("steps") or {}
    fresh = progress_heartbeat_fresh(job) if job is not None else run.status != "running"
    for key, title, group in groups:
        completed = [outcomes.get(step["name"], {}) for step in group]
        done = bool(group) and all(item.get("status") in {"done", "previewed"} for item in completed)
        unavailable = any(item.get("status") == "unavailable" for item in completed)
        count_values = [item["count"] for item in completed if type(item.get("count")) is int]
        phase = {
            "key": key,
            "label": title,
            "percent": 100 if done else None,
            "processed": sum(count_values) if count_values else None,
            "total": None,
            "state": "done" if done else "pending",
            "note": "Этап завершён" if done else "Ожидает",
        }
        coverage_entries = [
            entry
            for item in completed
            if isinstance(item.get("sources"), list)
            for entry in item["sources"]
            if isinstance(entry, dict)
        ]
        received_values = [entry["received"] for entry in coverage_entries if type(entry.get("received")) is int]
        covered_values = [entry["covered"] for entry in coverage_entries if type(entry.get("covered")) is int]
        if received_values and covered_values:
            phase["received"] = sum(received_values)
            phase["covered"] = sum(covered_values)
        done_entries = [
            entry for entry in coverage_entries if entry.get("status") == "done" and "lane" not in entry
        ]
        staged_entries = [entry for entry in coverage_entries if "staged_items" in entry]
        if (
            done_entries
            and len(staged_entries) == len(done_entries)
            and all(
                type(entry["staged_items"]) is int and 0 <= entry["staged_items"] <= 10**9
                for entry in staged_entries
            )
        ):
            phase["new_received"] = sum(entry["staged_items"] for entry in staged_entries)
        limit_codes = {
            code
            for entry in coverage_entries
            if isinstance(entry.get("reason"), str)
            for code in entry["reason"].split(";")
            if code
        }
        if limit_codes:
            phase["reason_text"] = "; ".join(
                _COVERAGE_REASON_TEXT.get(code, code) for code in sorted(limit_codes)
            )
        if not group:
            phase.update(note="Сбор новых данных не включён", state="skipped")
        elif not done:
            if unavailable:
                phase.update(note="Этап выполнен частично или недоступен", state="partial")
            elif first_unfinished and run.status == "running":
                phase.update(
                    note="Выполняется" if fresh else "Ожидаем обновления от обработчика",
                    state="running" if fresh else "unknown",
                )
            elif first_unfinished and run.status in {"failed", "cancelled", "unknown", "skipped"}:
                phase.update(note=label, state=run.status)
            elif run.status in {"failed", "cancelled", "unknown", "skipped"}:
                phase.update(note="Не выполнялся", state="skipped")
            elif run.status == "done":
                phase.update(note="Этап не подтверждён", state="unknown")
            elif not first_unfinished:
                phase.update(note="Начнётся после предыдущего этапа")
            first_unfinished = False
            error_detail = next(
                (
                    item["error"]
                    for item in completed
                    if isinstance(item.get("error"), str) and item["error"]
                ),
                None,
            )
            if error_detail:
                phase["error"] = error_detail
                phase["note"] = _step_error_note(error_detail)
        metrics = ((current_attempt_snapshot(job) or {}).get("records") or {}).get(key) if job is not None else None
        if metrics and phase["state"] == "running" and not done:
            processed, total = metrics.get("processed"), metrics.get("total")
            phase.update(
                percent=int(processed * 100 / total) if total and processed is not None else None,
                processed=processed,
                total=total,
            )
        if plan.get("dry_run"):
            phase.update(note="Проверочный запуск: модель не вызывается", percent=None)
        view["phases"].append(phase)
    return view
