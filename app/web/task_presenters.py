"""Task run and job status presentation models."""

from __future__ import annotations

from .task_shared import (
    CANCELLED_BEFORE_START_ERROR,
    OPERATOR_CANCELLED_ERROR,
    Any,
    Job,
    Request,
    datetime,
    plural,
    read_snapshot,
    timedelta,
    timezone,
)

JOB_TYPE_TITLES = {
    "collect": "Сбор данных",
    "analyze": "Анализ соцсетей",
    "digest": "Дайджест",
    "prune": "Очистка",
    "learn": "Обучение",
    "reflect": "Рефлексия",
}

OUTCOME_HEADLINES = {
    # `collect`'s headline is the count of *new* items, not the platform's response
    # size: the platform re-serves the same posts on every run, so "32 collected"
    # twice in a row said nothing about whether the second run found anything.
    # The second tuple is the fallback for jobs recorded before `new_items`
    # existed — better an honest total than a "0 новых" nobody measured.
    "collect": ("Новых записей", "new_items", ("Записей собрано", "items")),
    "analyze": ("Результатов анализа", "analyzed"),
    "digest": ("Отправлено сообщений", "messages_sent"),
    "prune": ("Записей удалено", "deleted"),
}


def _plural(n: int, one: str, few: str, many: str) -> str:
    """Russian count form: 1 запись / 2 записи / 5 записей.

    Now `deps.plural`; kept as a local alias so the call sites below read the
    way they were written.
    """
    return plural(n, one, few, many)


def _stat(value: Any, label: str) -> dict[str, Any]:
    """One stat tile: the number and the word that explains it.

    The old modal showed `источников: 2, собрано: 1, элементов: 12` — labels
    that sound like keys of a config, and `собрано` next to `элементов` reads as
    two versions of the same count. Each tile now carries its own noun so the
    number is readable without knowing the handler's dict.
    """
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 0
    return {"value": number, "label": label}


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _run_outcome(job_type: str, result: dict[str, Any]) -> str:
    """Classify a finished run: `ok` | `no_data` | `partial` | `skipped`.

    A green box reading «Новых записей: 0» looks like a failure, and a run
    where half the sources errored looks like a success — the numbers alone
    tell both lies. The outcome is what the modal's tone and label are chosen
    from, so "nothing new" and "partly broken" stop being things the reader
    has to infer from a stat tile.
    """
    if job_type == "collect":
        # Per-source failures are caught by the handler, so the job is `done`
        # even when every source failed — the outcome carries that instead.
        if _as_int(result.get("error")):
            return "partial"
        # A source deferred by a platform rate limit was not collected this run.
        if type(result.get("rate_limited")) is int and result["rate_limited"] > 0:
            return "partial"
        if result.get("dry_run"):
            return "dry_run"
        # Jobs recorded before `new_items` existed have no such key; fall back
        # to the total rather than calling a legacy run "no data".
        found = result.get("new_items", result.get("items", 0))
        return "no_data" if not _as_int(found) else "ok"
    if job_type == "analyze":
        # Only recorded nonnegative integer counters are known; never coerce
        # legacy/malformed values or add overlapping source/staged failures.
        if any(
            type(count) is int and count > 0
            for count in (
                result.get("error"),
                result.get("staged_errors"),
                result.get("collection_errors"),
                result.get("collection_rate_limited"),
            )
        ):
            return "partial"
        if result.get("dry_run"):
            return "dry_run"
        if _as_int(result.get("analyzed")):
            return "ok"
        # `skipped` conflates "no active scenario" with "nothing staged to
        # analyse"; the note below stays neutral instead of naming one cause.
        return "skipped" if _as_int(result.get("skipped")) else "no_data"
    if job_type == "prune":
        return "no_data" if not _as_int(result.get("deleted")) else "ok"
    return "ok"


_OUTCOME_LABELS = {
    "ok": "Готово",
    "no_data": "Новых данных нет",
    "partial": "Выполнено частично",
    "skipped": "Пропущено",
    "dry_run": "Тестовый прогон",
}

_OUTCOME_NOTES = {
    "collect": {
        "no_data": "Все источники ответили, но новых записей не нашлось — всё уже собрано ранее.",
        "partial": "Часть источников не ответила, требует авторизации или отложена из-за лимита запросов платформы — подробности ниже.",
        "dry_run": "Тестовый прогон: записи получены, но не сохранены; анализ не запускался.",
    },
    "analyze": {
        "no_data": "Нечего анализировать — новых данных нет.",
        "partial": "Анализ завершён частично: часть источников не удалось собрать или обработать.",
        "skipped": "Часть источников пропущена: нет активного сценария или нет накопленных записей для анализа — подробности в диагностике.",
        "dry_run": "Тестовый прогон: данные не сохранены, модель не вызывалась. Выключите «Тестовый прогон», чтобы выполнить анализ.",
    },
    "prune": {
        "no_data": "Удалять нечего — старых записей нет.",
    },
}


_ACTIVITY = {
    "collect": "Агент по очереди опрашивает источники и сохраняет новые публикации.",
    "analyze": "Агент анализирует собранные записи и готовит результаты и черновики действий.",
    "digest": "Агент собирает итоги за период и отправляет дайджест получателям.",
    "prune": "Удаляются устаревшие записи по правилам хранения данных.",
    "learn": "Агент изучает свежие результаты и обновляет свои выводы.",
    "reflect": "Агент разбирает свою недавнюю работу и сохраняет выводы.",
}
_PENDING_ACTIVITY = "Задача в очереди и начнётся, как только освободится обработчик."

_CANCEL_STOP_NOTE = "Остановка займёт до полуминуты: текущий шаг завершится, следующие не начнутся."
_CANCEL_UNCONFIRMED_NOTE = (
    "Прерванный запуск будет отмечен как неподтверждённый — проверьте результат перед повторным запуском."
)
_CANCEL_TYPE_NOTES = {
    "collect": ["Готовые анализы сохраняются в любом случае."],
    "analyze": [
        "Готовые результаты анализа сохранятся, их стоимость уже учтена.",
        "Необработанные записи останутся и будут проанализированы при следующем запуске.",
        "Подготовленные действия — черновики, сами они не выполняются.",
    ],
    "digest": ["Уже отправленные сообщения отозвать нельзя; часть получателей может не получить дайджест."],
    "prune": ["Уже удалённые записи восстановить нельзя; остальные будут удалены при следующей очистке."],
    "learn": ["Выводы, которые агент уже сохранил, останутся."],
    "reflect": ["Выводы, которые агент уже сохранил, останутся."],
}
_CONTENT_CHOICES = [
    {
        "value": "keep",
        "label": "Оставить собранные записи",
        "hint": "Рекомендуется: их обработает следующий анализ.",
    },
    {
        "value": "discard",
        "label": "Удалить собранные записи",
        "hint": (
            "Записи этого запуска, ещё не прошедшие анализ, будут удалены; " "следующий сбор сможет получить их снова."
        ),
    },
]


def _cancel_info(job: "Job") -> dict[str, Any]:
    """What the modal's «Отменить задачу» does for this job, in plain words."""
    job_type = job.job_type
    if job.status == "pending":
        if _as_int(getattr(job, "attempts", 0)):
            return {"kind": "unavailable", "reason": "Задача ждёт повторной попытки — отменить её отсюда нельзя."}
        return {
            "kind": "before_start",
            "title": "Отменить запуск?",
            "notes": ["Задача ещё не началась — ничего не будет собрано, отправлено или изменено."],
            "confirm": "Отменить запуск",
        }
    info: dict[str, Any] = {
        "kind": "running",
        "title": "Остановить задачу?",
        "notes": [_CANCEL_STOP_NOTE, *_CANCEL_TYPE_NOTES.get(job_type, []), _CANCEL_UNCONFIRMED_NOTE],
        "confirm": "Остановить задачу",
    }
    if job_type == "collect":
        info["content_question"] = "Что сделать с записями, которые этот запуск уже сохранил?"
        info["content_choices"] = _CONTENT_CHOICES
    return info


_STEP_NOTES = {"running": "выполняется…", "waiting": "", "skipped": "пропущен", "stopped": "остановлено"}


def _progress_view(job: "Job", *, stopped: bool = False) -> dict[str, Any] | None:
    """Per-source progress of the current, sufficiently live attempt."""
    from app.web.task_progress import current_attempt_snapshot

    snapshot = current_attempt_snapshot(job)
    if snapshot is None or not snapshot["total"]:
        return None
    steps = []
    raw_progress = None
    for item in snapshot["items"]:
        state = item["state"]
        if state == "running" and item.get("source_id"):
            from app.web.analysis_progress import project_job

            raw_progress = project_job(job, item["source_id"])
        if stopped and state == "running":
            state = "stopped"
        error = item.get("error") is True or item.get("outcome") == "error"
        if state == "done":
            note = "ошибка" if error else _source_note(item)
        else:
            note = _STEP_NOTES.get(state, "")
        steps.append(
            {
                "source_id": item.get("source_id"),
                "name": item["name"],
                "state": state,
                "note": note,
                "error": state == "done" and error,
            }
        )
    total, completed = snapshot["total"], snapshot["completed"]
    return {
        "phase": {
            "collection": "Сбор новых данных",
            "analysis": "Анализ данных",
        }.get(snapshot.get("phase"), "Обработка источников"),
        "total": total,
        "completed": completed,
        "percent": int(completed * 100 / total),
        "current": None if stopped else snapshot["current"],
        "steps": steps,
        "hidden_before": snapshot["first"],
        "hidden_after": max(0, total - snapshot["first"] - len(steps)),
        "raw_progress": raw_progress,
    }


def _cancelled_summary(job: "Job", title: str, task_name: str | None) -> dict[str, Any]:
    """A cancelled run is its own outcome, not an error with a raw message."""
    before_start = job.error == CANCELLED_BEFORE_START_ERROR
    result = job.result if isinstance(job.result, dict) else {}
    if before_start:
        notes = ["Задача отменена до начала — ничего не выполнялось."]
    else:
        notes = [
            "Задача остановлена по запросу.",
            "Результат прерванного запуска не подтверждён — проверьте данные перед повторным запуском.",
        ]
    cancellation = result.get("cancellation")
    if isinstance(cancellation, dict) and job.job_type == "collect":
        if cancellation.get("discard_collected") is True:
            discarded = cancellation.get("discarded")
            if type(discarded) is int and discarded >= 0:
                notes.append(
                    f"Удалено записей этого запуска: {discarded}."
                    if discarded
                    else "Записей этого запуска для удаления не нашлось."
                )
            if cancellation.get("settled") is not True:
                notes.append("Записи, сохранённые после отмены, будут удалены, когда обработчик остановится.")
        elif cancellation.get("discard_collected") is False:
            notes.append("Собранные записи сохранены — их обработает следующий анализ.")
    summary: dict[str, Any] = {
        "status": "cancelled",
        "label": "Отменено до начала" if before_start else "Задача остановлена",
        "title": title,
        "notes": notes,
    }
    progress = None if before_start else _progress_view(job, stopped=True)
    if progress is not None:
        summary["progress"] = progress
    if task_name:
        summary["task_name"] = task_name
    # A run cancelled before it started wrote nothing, so there is no raw
    # coverage to report; an operator-cancelled or failed run keeps the
    # attempt-matched snapshot the handler persisted while it ran.
    if job.job_type == "analyze" and not before_start:
        summary["raw_coverage"] = _raw_coverage(job)
    return summary


def _job_summary(job: "Job", task_name: str | None = None) -> dict[str, Any]:
    """Task type, outcome and bounded counters for the operator job queue."""
    status = job.status
    job_type = job.job_type

    if status in ("pending", "running"):
        label = f"Выполнение задачи «{task_name}»" if task_name else "Выполнение задачи"
        summary: dict[str, Any] = {
            "status": status,
            "label": label,
            "title": JOB_TYPE_TITLES.get(job_type, job_type),
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "started_at": job.started_at.isoformat() if job.started_at else None,
            "activity": _PENDING_ACTIVITY if status == "pending" else _ACTIVITY.get(job_type, ""),
            "cancel": _cancel_info(job),
        }
        if status == "running":
            from app.web.task_progress import progress_heartbeat_fresh

            summary["heartbeat_unconfirmed"] = not progress_heartbeat_fresh(job)
        if status == "running":
            progress = _progress_view(job)
            if progress is not None:
                summary["progress"] = progress
                if job_type == "analyze" and progress.get("phase") == "collection":
                    summary["activity"] = "Агент собирает новые публикации перед анализом накопленных записей."
        # A job nobody claimed is not "running" — it is waiting for a worker.
        # Without this the modal dead-ends on its client timeout and the row
        # keeps a spinner for a job that never started, which reads as a hang.
        if status == "pending" and job.created_at:
            queued_for = datetime.now(timezone.utc) - job.created_at
            if queued_for > timedelta(minutes=2):
                summary["hint"] = (
                    "Задача ждёт в очереди — похоже, worker не запущен "
                    "(python -m app.runtime или python -m app.worker)"
                )
        return summary
    if status == "failed" and job.error in (OPERATOR_CANCELLED_ERROR, CANCELLED_BEFORE_START_ERROR):
        return _cancelled_summary(job, JOB_TYPE_TITLES.get(job_type, job_type), task_name)
    if status == "failed":
        summary = {
            "status": "failed",
            "label": "Ошибка",
            "title": JOB_TYPE_TITLES.get(job_type, job_type),
            "error": (job.error or "Неизвестная ошибка")[:300],
        }
        if job_type == "analyze":
            summary["raw_coverage"] = _raw_coverage(job)
            progress = _progress_view(job, stopped=True)
            if progress is not None:
                summary["progress"] = progress
        return summary

    result = job.result or {}
    title = JOB_TYPE_TITLES.get(job_type, job_type)

    # The headline is the number that answers "did it work?" — the one the user
    # pressed the button for. Everything else is context.
    headline = None
    if job_type in OUTCOME_HEADLINES:
        spec = OUTCOME_HEADLINES[job_type]
        word, key = spec[0], spec[1]
        if len(spec) > 2 and result.get(key) is None:
            # The counter did not exist for this job — report what *was* recorded
            # under its own name instead of inventing a zero.
            word, key = spec[2]
        try:
            count = int(result.get(key, 0) or 0)
        except (TypeError, ValueError):
            count = 0
        noun = (
            _plural(count, "результат", "результата", "результатов")
            if job_type == "analyze"
            else _plural(count, "запись", "записи", "записей")
        )
        headline = {"value": count, "label": word, "noun": noun}

    stats: list[dict[str, Any]] = []
    if job_type == "collect":
        stats = [
            _stat(result.get("sources", 0), "источников опрошено"),
            _stat(result.get("collected", 0), "ответили данными"),
            _stat(result.get("items", 0), "получено записей"),
            _stat(result.get("empty", 0), "без содержимого"),
            # `error`, not `failed`: the handler writes `error`, so this counter
            # used to read 0 for every run that actually had failures.
            _stat(result.get("error", 0), "ошибок"),
        ]
        if type(result.get("rate_limited")) is int and result["rate_limited"] > 0:
            stats.append(_stat(result["rate_limited"], "отложено (лимит запросов)"))
    elif job_type == "analyze":
        stats = [
            _stat(result.get("sources", 0), "источников проверено"),
            _stat(result.get("actions_created", 0), "действий создано"),
            _stat(result.get("skipped", 0), "пропущено"),
        ]
        if isinstance(result.get("collection"), dict):
            collection = result["collection"]
            stats.extend(
                [
                    _stat(collection.get("collected", 0), "источников собрали данные"),
                    _stat(collection.get("new_items", 0), "новых записей"),
                    _stat(collection.get("error", 0), "ошибок сбора"),
                ]
            )
        for key, label in (
            ("error", "источников с ошибками"),
            ("staged_errors", "ошибок обработки накопленных данных"),
        ):
            count = result.get(key)
            if type(count) is int and count >= 0:
                stats.append(_stat(count, label))
    elif job_type == "digest":
        stats = [_stat(result.get("period", "—"), "период")]
    elif job_type == "prune":
        stats = [_stat(result.get("deleted", 0), "записей удалено")]

    outcome = _run_outcome(job_type, result)
    summary: dict[str, Any] = {
        "status": "done",
        "label": _OUTCOME_LABELS[outcome],
        "title": title,
        "stats": stats,
        "outcome": outcome,
        "outcome_label": _OUTCOME_LABELS[outcome],
    }
    note = _OUTCOME_NOTES.get(job_type, {}).get(outcome)
    if job_type == "analyze" and outcome == "partial":
        note = (
            "Обнаружены ошибки анализа. Полнота результата не подтверждена; "
            "ошибки источников и обработки накопленных данных могут пересекаться."
        )
    if result.get("dry_run"):
        prefix = "Тестовый прогон: данные не сохранены, модель не вызывалась."
        note = f"{prefix} {note}" if note else prefix
    if note:
        summary["outcome_note"] = note
    if job_type == "analyze":
        summary["raw_coverage"] = _raw_coverage(job)
    if headline is not None:
        summary["headline"] = headline
    if task_name:
        summary["task_name"] = task_name
    return summary


def _snapshot_coverage_rows(result: dict, attempts: Any) -> list[dict]:
    """Attempt-matched persisted items as coverage rows.

    An operator-cancelled or failed mid-run `analyze` job never finalized its
    handler stats, so its `result` carries no `per_source` — only the attempt-
    matched progress snapshot it wrote while running. Those raw counters are
    what the modal should keep showing. `read_snapshot` already rejects a stale
    attempt and malformed items, so nothing here can leak a foreign generation.
    """
    snapshot = read_snapshot(result, attempts)
    rows = []
    for item in (snapshot or {}).get("items") or []:
        if not item.get("source_id"):
            continue
        rows.append(
            {
                "source_id": item["source_id"],
                "name": item.get("name"),
                "raw_total": item.get("raw_total"),
                "raw_processed": item.get("raw_processed"),
                "raw_selected": item.get("raw_selected"),
            }
        )
    return rows


def _raw_coverage(job: "Job") -> list[dict[str, Any]]:
    """Per-source persisted raw coverage; malformed or missing values stay unknown."""
    result = job.result if isinstance(job.result, dict) else {}
    if getattr(job, "error", None) == CANCELLED_BEFORE_START_ERROR:
        return []
    status = getattr(job, "status", None)
    if status == "pending":
        return []
    if status == "done":
        per_source = result.get("per_source")
        rows = per_source if isinstance(per_source, list) else []
    elif status in ("running", "failed", "cancelled"):
        rows = _snapshot_coverage_rows(result, getattr(job, "attempts", None))
    else:
        return []
    coverage = []
    for row in rows[:50]:
        if not isinstance(row, dict) or type(row.get("source_id")) is not int:
            continue
        total, processed = row.get("raw_total"), row.get("raw_processed")
        if type(total) is not int or not 0 <= total <= 10**9:
            total = None
        if type(processed) is not int or not 0 <= processed <= 10**9 or (total is not None and processed > total):
            processed = None
        percent = int(processed * 100 / total) if total and processed is not None else None
        name = row.get("name") if type(row.get("name")) is str else "Источник"
        coverage.append(
            {
                "source_id": row["source_id"],
                "name": name[:80],
                "total": total,
                "processed": processed,
                "percent": percent,
            }
        )
    return coverage


def _diagnostics_view(job: "Job", source_id: int | None = None) -> dict[str, Any]:
    """Allowlisted admin-only diagnostics of the live attempt; safe for HTML/JSON.

    Only bounded correlations and timestamps, never raw provider text: the job id,
    attempt, heartbeat and progress timestamps, the selected/remaining raw counts,
    and one allowlisted error code. `job.error` is truncated and only surfaced
    when it is exactly an allowed code — never verbatim error text.
    """
    result = job.result if isinstance(job.result, dict) else {}
    status = getattr(job, "status", None)
    before_start = getattr(job, "error", None) == CANCELLED_BEFORE_START_ERROR
    progress = None if status == "pending" or before_start else read_snapshot(result, getattr(job, "attempts", None))
    per_source = result.get("per_source") if isinstance(result.get("per_source"), list) else []
    snapshot_rows = [] if before_start else _snapshot_coverage_rows(result, getattr(job, "attempts", None))
    if status == "done":
        if source_id is not None:
            current = next(
                (row for row in per_source if isinstance(row, dict) and row.get("source_id") == source_id), {}
            )
            if not current:
                current = next((row for row in snapshot_rows if row.get("source_id") == source_id), {})
        else:
            current = {}
            if per_source:
                final_rows = [row for row in per_source if isinstance(row, dict)]
                selected_rows = [row.get("raw_selected") for row in final_rows]
                remaining_rows = [
                    row.get("raw_total") - row.get("raw_processed")
                    for row in final_rows
                    if type(row.get("raw_total")) is int
                    and type(row.get("raw_processed")) is int
                    and 0 <= row["raw_processed"] <= row["raw_total"] <= 10**9
                ]
                current = {
                    "raw_selected": (
                        sum(selected_rows)
                        if selected_rows and all(type(v) is int and 0 <= v <= 10**9 for v in selected_rows)
                        else None
                    ),
                    "remaining": (
                        sum(remaining_rows)
                        if len(final_rows) == len(per_source) and len(remaining_rows) == len(final_rows)
                        else None
                    ),
                }
    elif status == "pending":
        # A retry remains at the prior attempt number until claimed. Its saved
        # snapshot is therefore not current progress even if attempt numbers match.
        current = {}
    elif source_id is not None:
        current = next((row for row in snapshot_rows if row.get("source_id") == source_id), {})
    else:
        items = (progress or {}).get("items", [])
        current = next((row for row in items if row.get("state") == "running"), {})
        if not current:
            current = next((row for row in reversed(items) if row.get("raw_selected") is not None), {})
    allowed_codes = {"storage_operation_failed", "provider_failed", "timeout", "cancelled", "unknown"}
    error = str(getattr(job, "error", "") or "")[:80]
    code = error if error in allowed_codes else ("unknown" if error else None)
    if code is None:
        # The run's own LLM journal outcome (failed_transport / failed_output),
        # written into the per-source snapshot by the handler. Identifier-shaped
        # values only: diagnosis codes, never provider or exception text.
        run_code = current.get("error_code") if isinstance(current, dict) else None
        if isinstance(run_code, str) and run_code.isidentifier() and len(run_code) <= 64:
            code = run_code
    selected = current.get("raw_selected")
    if type(selected) is not int or not 0 <= selected <= 10**9:
        selected = None
    updated_at = (progress or {}).get("updated_at")
    try:
        updated_at = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=timezone.utc)
        updated_at = updated_at.astimezone(timezone.utc).isoformat()
    except (AttributeError, TypeError, ValueError):
        updated_at = None
    total, processed = current.get("raw_total"), current.get("raw_processed")
    remaining = current.get("remaining")
    if (
        remaining is None
        and type(total) is int
        and type(processed) is int
        and 0 <= total <= 10**9
        and 0 <= processed <= total
    ):
        remaining = total - processed
    if type(remaining) is not int or not 0 <= remaining <= 10**9:
        remaining = None
    locked_at = getattr(job, "locked_at", None)
    if isinstance(locked_at, datetime):
        locked_at = locked_at if locked_at.tzinfo else locked_at.replace(tzinfo=timezone.utc)
        heartbeat_at = locked_at.astimezone(timezone.utc).isoformat()
    else:
        heartbeat_at = None
    job_id = getattr(job, "id", None)
    if type(job_id) is not int or not 0 < job_id <= 10**9:
        job_id = None
    attempt = getattr(job, "attempts", None)
    if type(attempt) is not int or not 0 <= attempt <= 10**9:
        attempt = None
    # Per-source bounded causes. A collection failure is recorded as a platform
    # code (`api_15`) plus an allowlisted hint; raw provider text stays out. An
    # `empty` outcome is included too: "no posts in the window" is the answer an
    # operator is looking for when nothing was collected.
    source_errors: list[dict[str, Any]] = []
    for row in (per_source or snapshot_rows)[:20]:
        if not isinstance(row, dict):
            continue
        collection = row.get("collection") if isinstance(row.get("collection"), dict) else {}
        outcome = row.get("outcome") or collection.get("outcome")
        # A row-level code, never the job-level one: reusing `code` here would
        # overwrite the run's own diagnosis with the last source's.
        row_code = row.get("error_code") or collection.get("error_code")
        hint = row.get("error_hint") or collection.get("error_hint") or row.get("auth_hint")
        if not hint and outcome == "empty":
            hint = "нет записей в выбранном окне"
        if not hint and outcome == "rate_limited":
            hint = "платформа просит повторить позже"
        name = row.get("name") if type(row.get("name")) is str else "Источник"
        items = row.get("items", collection.get("items"))
        new_items = row.get("new_items", collection.get("new_items"))
        selection = collection.get("selection") if isinstance(collection.get("selection"), dict) else {}
        eligible = selection.get("eligible")
        rejected = selection.get("rejected")
        source_errors.append(
            {
                "source_id": row.get("source_id") if type(row.get("source_id")) is int else None,
                "name": name[:80],
                "outcome": outcome if isinstance(outcome, str) else None,
                "error_code": row_code[:64] if isinstance(row_code, str) else None,
                "error_hint": hint[:120] if isinstance(hint, str) else None,
                "items": items if type(items) is int and 0 <= items <= 10**9 else None,
                "new_items": new_items if type(new_items) is int and 0 <= new_items <= 10**9 else None,
                "eligible": eligible if type(eligible) is int and 0 <= eligible <= 10**9 else None,
                "rejected": rejected if type(rejected) is int and 0 <= rejected <= 10**9 else None,
                # Present when the source collected on the deployment credential
                # only: the reason, and where the person authorises without
                # leaving this modal.
                "narrowed_access": _narrowed_access(row.get("narrowed_access") or collection.get("narrowed_access")),
            }
        )
    return {
        "job_id": job_id,
        "attempt": attempt,
        "heartbeat_at": heartbeat_at,
        "progress_updated_at": updated_at,
        "selected": selected,
        "remaining": remaining,
        "error_code": code,
        "source_errors": source_errors,
        # One entry per platform whose sources ran on the deployment credential:
        # the modal shows «собрано узко» with the authorisation link inline.
        "narrowed_platforms": _narrowed_platforms(source_errors),
    }


def _narrowed_platforms(source_errors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group the per-source narrowing notes by platform, in first-seen order.

    The modal names the platform once with a count instead of repeating the same
    sentence for every source that ran on L1.
    """
    grouped: dict[str, dict[str, Any]] = {}
    for row in source_errors:
        access = row.get("narrowed_access")
        if not isinstance(access, dict):
            continue
        platform = access["platform"]
        entry = grouped.setdefault(
            platform,
            {
                "platform": platform,
                "hint": access["hint"],
                "destination": access["destination"],
                "sources": [],
            },
        )
        sources = entry["sources"]
        name = row.get("name")
        if isinstance(name, str) and name and len(sources) < 10:
            sources.append(name)
    return list(grouped.values())


def _narrowed_access(value: Any) -> dict[str, str] | None:
    """Bounded "collected on the deployment credential" note for one source.

    `hint` is written for a person and is the only text shown; `destination` is
    the authorisation page for that platform, so the modal can offer the fix in
    place. Unknown platforms fall back to the connections tab rather than a
    broken link.
    """
    if not isinstance(value, dict):
        return None
    platform = value.get("platform")
    hint = value.get("hint")
    if not isinstance(platform, str) or not platform.strip():
        return None
    from app.services.social.connections import authorisation_target

    return {
        "platform": platform[:32],
        "hint": (hint if isinstance(hint, str) else "")[:200],
        "destination": authorisation_target(platform.strip()),
    }


def _diagnostics_admin(request: Request) -> bool:
    """Diagnostics need a valid workspace membership with the admin role, or a platform admin.

    Workspace *owner alone* is insufficient: the owner is not necessarily an
    admin, and analytics detail is an explicit role grant, not an implicit
    side effect of ownership. The membership list is the middleware-resolved
    `tenant_users` web memberships, so `channel`/`is_active` already hold; the
    role still has to be checked per-membership, never via a generic grant.
    """
    user = getattr(request.state, "web_user", None)
    if user is None or not getattr(user, "is_active", False):
        return False
    tenant_id = getattr(request.state, "tenant_id", None)
    if type(tenant_id) is not int or tenant_id <= 0:
        return False
    user_id = getattr(user, "id", None)
    if type(user_id) is not int or user_id <= 0:
        return False
    valid_membership = False
    workspace_admin = False
    for membership in getattr(request.state, "memberships", None) or []:
        if (
            getattr(membership, "tenant_id", None) == tenant_id
            and getattr(membership, "user_id", None) == user_id
            and getattr(membership, "channel", None) == "web"
            and getattr(membership, "is_active", None) is True
            and getattr(membership, "role", None) is not None
        ):
            valid_membership = True
            workspace_admin = str(getattr(membership.role, "codename", "")) == "admin"
            break
    return valid_membership and (workspace_admin or bool(getattr(user, "is_platform_admin", False)))


__all__ = [name for name in globals() if not name.startswith("__")]
