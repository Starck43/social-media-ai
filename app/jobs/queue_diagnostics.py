"""Redacted operator diagnostics. No routes, permissions or provider calls."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from app.jobs.recovery_policy import OUTCOME_UNCONFIRMED_PREFIX, outcome_unconfirmed

if TYPE_CHECKING:
    from app.models.scheduling.job import Job

_REVIEW_CODES = ("partial_delivery_requires_review", "digest_run_in_progress_requires_review")


def _safe_job_diagnostic(job: Job) -> dict[str, str]:
    """Return fixed, non-sensitive guidance; never render raw exception text."""
    result = job.result if isinstance(job.result, dict) else {}
    raw = " ".join(str(value) for value in (job.error or "", result.get("diagnostic_code", ""))).lower()
    error_kind = ""
    if type(job.error) is str and job.error.startswith("Queue outcome unconfirmed; inspect before retry. "):
        candidate = job.error.removeprefix("Queue outcome unconfirmed; inspect before retry. ").split(" ", 1)[0]
        if candidate in {
            "timeout",
            "connection_error",
            "io_error",
            "value_error",
            "type_error",
            "runtime_error",
            "unknown_error",
        }:
            error_kind = candidate
    if error_kind == "timeout":
        return {
            "code": "timeout",
            "stage": "handler",
            "job_id": str(job.id),
            "counts": "",
            "title": "Время ожидания истекло",
            "detail": "Внешняя операция не ответила вовремя; результат мог быть неполным.",
            "action": "Проверьте состояние платформы перед повторным запуском.",
        }
    if error_kind == "connection_error":
        return {
            "code": error_kind,
            "stage": "handler",
            "job_id": str(job.id),
            "counts": "",
            "title": "Ошибка соединения",
            "detail": "Подключение к внешнему сервису не установлено.",
            "action": "Проверьте доступность сервиса и состояние результата перед повтором.",
        }
    if error_kind == "io_error":
        return {
            "code": error_kind,
            "stage": "handler",
            "job_id": str(job.id),
            "counts": "",
            "title": "Ошибка ввода-вывода",
            "detail": "Операция с сетью или хранилищем завершилась ошибкой.",
            "action": "Проверьте инфраструктуру и сохранённый результат.",
        }
    diagnostic = {
        "code": "job_failed",
        "stage": "handler",
        "title": "Ошибка выполнения",
        "detail": "Обработчик не завершил задание.",
        "action": "Проверьте параметры задачи и журнал сервера; затем повторите запуск.",
    }
    if outcome_unconfirmed(job.error):
        diagnostic.update(
            code="outcome_unconfirmed",
            title="Результат не подтверждён",
            detail="Возможный внешний эффект нужно проверить вручную.",
            action="Проверьте целевую платформу перед повторным запуском.",
        )
    elif "partial_delivery_requires_review" in raw:
        diagnostic.update(
            code="partial_delivery_requires_review",
            stage="delivery",
            title="Частичная отправка",
            detail="Часть внешних действий могла выполниться.",
            action="Сверьте отправленные материалы и продолжите вручную.",
        )
    elif "digest_run_in_progress_requires_review" in raw:
        diagnostic.update(
            code="digest_run_in_progress_requires_review",
            stage="delivery",
            title="Отправка дайджеста требует проверки",
            detail="Нельзя подтвердить итог доставки.",
            action="Проверьте историю отправок до повтора.",
        )
    elif job.status == "done" and _job_has_attention(job):
        diagnostic.update(
            code="partial_result",
            stage="processing",
            title="Частичный результат",
            detail="Выполнение завершилось с неполным результатом.",
            action="Откройте задачу и проверьте отчёт перед следующим запуском.",
        )
    counts = result.get("counts") if isinstance(result.get("counts"), dict) else result
    measured = [
        f"{key}: {value}"
        for key, value in counts.items()
        if key in {"processed", "created", "updated", "failed", "skipped", "sent", "total"}
        and type(value) is int
        and value >= 0
    ]
    diagnostic["counts"] = ", ".join(measured[:5])
    diagnostic["job_id"] = str(job.id)
    return diagnostic


def _job_requires_review(job: Job) -> bool:
    if job.status == "failed" and outcome_unconfirmed(job.error):
        return True
    result = job.result if isinstance(job.result, dict) else {}
    if any(
        str(result.get(key, "")).strip().lower() in {"true", "1", "yes"}
        for key in ("needs_review", "review_required", "operator_review", "delivery_review")
    ):
        return True
    return any(
        code in str(result.get(key, "")).lower() or code in str(job.error or "").lower()
        for code in _REVIEW_CODES
        for key in ("status", "error", "diagnostic_code", "delivery_status")
    )


def _job_has_attention(job: Job) -> bool:
    """Conservative projection for done rows surfaced in the active view."""
    if job.status != "done":
        return False
    if _job_requires_review(job):
        return True
    result = job.result if isinstance(job.result, dict) else {}

    def text(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, (dict, list)):
            return "[malformed]"
        if isinstance(value, bool):
            return str(value).lower()
        return str(value).strip().lower()

    if text(result.get("status")) in {"partial", "partial_success", "failed", "error", "requires_review"}:
        return True
    if any(
        text(result.get(key)) in {"true", "1", "yes"}
        for key in ("needs_review", "review_required", "operator_review", "delivery_review")
    ):
        return True
    for key in ("status", "error", "diagnostic_code", "delivery_status"):
        value = text(result.get(key))
        if any(code in value for code in _REVIEW_CODES):
            return True
    for key in ("error", "errors", "staged_errors", "rate_limited", "collection_errors", "collection_rate_limited"):
        value = text(result.get(key))
        if value not in {"", "0", "false", "null", "none"}:
            # Malformed non-scalar counters are visible for review, never cast.
            return True
    return False


# Queue-health thresholds, shown as counts and ages only (no payload/error text).
# A due job still `pending` this long after `run_at` was not claimed: the worker
# loop is stopped or busy with one long job.
OVERDUE_PENDING_MINUTES = 15
# Mirrors the default cutoff of `JobManager.reap_stale`, which the worker loop
# runs before every claim and which quarantines older `running` rows. A row
# still `running` past it therefore means that loop (and its reaper) is not running.
STALE_RUNNING_MINUTES = 30


def _as_utc(value: datetime | None) -> datetime | None:
    """Treat a naive timestamp as UTC so comparisons never raise."""
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def queue_signals(rows: list[Job], now: datetime) -> dict[str, int | None]:
    """Aggregated, redacted queue-health signals over the given rows.

    `overdue_pending` / `oldest_overdue_minutes`: due rows nobody claimed.
    `stale_running`: claims older than the reaper cutoff that are still open.
    `unconfirmed_failed`: failures whose external outcome is unknown, counted
    across all rows rather than only the visible history page.
    Only counts and whole minutes are returned; no row content is exposed.
    """
    overdue_cutoff = now - timedelta(minutes=OVERDUE_PENDING_MINUTES)
    stale_cutoff = now - timedelta(minutes=STALE_RUNNING_MINUTES)
    overdue_ages: list[timedelta] = []
    stale_running = 0
    unconfirmed_failed = 0
    quarantined = 0
    for job in rows:
        if job.status == "pending":
            run_at = _as_utc(job.run_at)
            if run_at is not None and run_at <= overdue_cutoff:
                overdue_ages.append(now - run_at)
        elif job.status == "running":
            locked_at = _as_utc(job.locked_at)
            if locked_at is not None and locked_at < stale_cutoff:
                stale_running += 1
        elif job.status == "failed":
            if outcome_unconfirmed(job.error):
                unconfirmed_failed += 1
            if isinstance(job.error, str) and job.error.startswith(OUTCOME_UNCONFIRMED_PREFIX):
                quarantined += 1
    return {
        "overdue_pending": len(overdue_ages),
        "oldest_overdue_minutes": int(max(overdue_ages).total_seconds() // 60) if overdue_ages else None,
        "stale_running": stale_running,
        "unconfirmed_failed": unconfirmed_failed,
        "quarantined": quarantined,
    }


def _safe_terminal_delete_criteria():
    from sqlalchemy import and_, func, or_

    from app.jobs.attempt_budget import ATTEMPT_BUDGET_STOP_PREFIX
    from app.jobs.recovery_policy import OPERATOR_CANCELLED_ERROR, OUTCOME_UNCONFIRMED_PREFIX
    from app.models.scheduling.job import Job

    safe_error = or_(
        Job.error.is_(None),
        and_(
            Job.error != OPERATOR_CANCELLED_ERROR,
            Job.error != "Cancelled before start",
            ~Job.error.startswith(OUTCOME_UNCONFIRMED_PREFIX),
            ~Job.error.startswith(ATTEMPT_BUDGET_STOP_PREFIX),
            *(~func.lower(Job.error).contains(code) for code in _REVIEW_CODES),
        ),
    )
    safe_result = and_(
        *(
            or_(
                Job.result[key].as_string().is_(None),
                func.lower(Job.result[key].as_string()).notin_(("true", "1", *_REVIEW_CODES)),
            )
            for key in (
                "needs_review",
                "review_required",
                "operator_review",
                "delivery_review",
                "status",
                "error",
                "diagnostic_code",
                "delivery_status",
            )
        )
    )
    return safe_error, safe_result
