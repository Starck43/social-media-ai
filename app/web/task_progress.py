"""Pure task-run presentation, shared by full and compact views."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.jobs.progress import read_snapshot
from app.jobs.progress_metrics import count, record_metrics
from app.jobs.recovery_policy import CANCELLED_BEFORE_START_ERROR, OPERATOR_CANCELLED_ERROR

# Colors identify sources, never success/failure. Outcome also has explicit text.
COLORS = ("#087f98", "#3579a2", "#6964a5", "#526c42", "#91604c", "#886080")
UNSUCCESSFUL = {"error", "auth_required", "rate_limited"}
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


def _rows(value):
    if not isinstance(value, list):
        return []
    result = {}
    for row in value:
        if isinstance(row, dict) and type(row.get("source_id")) is int and 0 < row["source_id"] <= 10**9:
            result[row["source_id"]] = row
    return list(result.values())


def source_statuses(job) -> dict:
    """Latest run only, fixed action labels, never raw error messages or hints."""
    if job is None or job.status == "pending" or not progress_heartbeat_fresh(job):
        return {}
    result = job.result if isinstance(job.result, dict) else {}
    if job.status == "done":
        rows = _rows(result.get("per_source"))
    else:
        snapshot = current_attempt_snapshot(job)
        rows = _rows((snapshot or {}).get("items"))
    statuses = {}
    for row in rows:
        collection = row.get("collection") if isinstance(row.get("collection"), dict) else row
        outcome = collection.get("outcome")
        label, failed = "", False
        if outcome in UNSUCCESSFUL or row.get("collection_error") is True:
            failed = True
            label = {"auth_required": "Сбор: нужна авторизация", "rate_limited": "Сбор отложен: лимит запросов"}.get(
                outcome, "Ошибка сбора"
            )
        elif row.get("error") is True or row.get("staged_error") is True:
            failed, label = True, "Ошибка анализа"
        elif outcome == "empty":
            label = "Сбор: нет данных за выбранный период"
        elif outcome == "collected" and count(collection.get("new_items")) == 0:
            label = "Сбор: новых данных нет"
        if label:
            # Even an identifier-shaped arbitrary string could be a secret.
            code = row.get("error_code") or collection.get("error_code")
            safe_code = (
                code
                if isinstance(code, str)
                and (
                    re.fullmatch(r"api_\d{1,6}", code)
                    or code
                    in {
                        "timeout",
                        "rate_limited",
                        "provider_failed",
                        "storage_operation_failed",
                        "failed_output",
                        "failed_transport",
                        "authorization_required",
                    }
                )
                else None
            )
            statuses[row["source_id"]] = {"label": label, "failed": failed, "code": safe_code}
    return statuses


def sidebar_sources(inventory, job, *, admin=False):
    """Decorate only authorized current inventory, not historical foreign IDs."""
    statuses = source_statuses(job)
    return [
        dict(
            source,
            shade=source["source_id"] % len(COLORS),
            color=COLORS[source["source_id"] % len(COLORS)],
            last_action=statuses.get(source["source_id"], {}).get("label"),
            failed=statuses.get(source["source_id"], {}).get("failed", False),
            code=statuses.get(source["source_id"], {}).get("code") if admin else None,
        )
        for source in inventory
    ]


def _final_metrics(result, phase, job_type):
    rows = _rows(result.get("per_source"))
    expected = count(result.get("sources"))
    if phase == "collection" and job_type == "analyze":
        collection = result.get("collection")
        if not isinstance(collection, dict):
            return None
        expected = count(collection.get("sources"))
        rows = [dict(row.get("collection") or {}, source_id=row["source_id"]) for row in rows]
    sources = [SimpleNamespace(id=row["source_id"]) for row in rows]
    metrics = record_metrics(sources, rows, phase, complete=True)
    if expected is None or expected != len(rows):
        metrics["total"] = None
        metrics["source_total"] = expected if expected is not None else len(rows)
        metrics["completed"] = False
    return metrics


def _phase(key, metrics, state, *, dry_run=False, disabled=False):
    metrics = metrics or {}
    done, total = metrics.get("processed"), metrics.get("total")
    if disabled:
        done, total = None, None
    segments = []
    raw_segments = metrics.get("segments", [])
    # Unknown totals use source slots, never a fabricated record percentage.
    sizes = [r.get("total") for r in raw_segments]
    weighted = bool(total) and all(size is not None for size in sizes) and sum(sizes) == total
    for row in raw_segments:
        size, value = row.get("total"), row.get("processed")
        fraction = min(100, int(value * 100 / size)) if value is not None and size else 0
        segments.append(
            {
                "source_id": row["source_id"],
                "shade": row["source_id"] % len(COLORS),
                "color": COLORS[row["source_id"] % len(COLORS)],
                "weight": size if weighted else 1,
                "fill": fraction,
                "failed": row.get("failed") is True,
                "failed_width": max(2, 100 - fraction),
            }
        )
    percent = int(done * 100 / total) if total and done is not None else None
    label = "Сбор данных" if key == "collection" else "Анализ данных"
    if disabled:
        note = "Сбор новых данных в этом запуске не включён."
    elif dry_run:
        note = (
            "Получено для проверки. Данные не сохраняются."
            if key == "collection"
            else "Модель не вызывается. Успешный анализ не засчитывается."
        )
        if key == "analysis":
            done, total, percent, segments = None, None, None, []
    elif state == "pending":
        note = "Ожидает получения задания."
    elif done is None:
        note = "Счётчики этого этапа пока недоступны."
    elif total is None:
        note = "Общий объём уточняется; сегменты обозначают источники, а не доли записей."
    elif total == 0:
        note = "Нет записей для обработки."
    elif key == "collection":
        note = "Успешно получено из источников для этого запуска."
    else:
        note = f"Успешно обработано · из выборки этого запуска: осталось {max(0, total - done)}."
    return {
        "key": key,
        "label": label,
        "processed": done,
        "total": total,
        "percent": percent,
        "segments": segments,
        "note": note,
        "state": state,
        "disabled": disabled,
    }


def project_run(job, task=None, *, authorized=True):
    """Job evidence wins over mutable task settings; pending ignores old attempts."""
    job_type = getattr(job, "job_type", None) or getattr(task, "job_type", None)
    if job_type not in {"collect", "analyze"}:
        return None
    result = getattr(job, "result", None)
    result = result if isinstance(result, dict) else {}
    payload = getattr(job, "payload", None)
    payload = payload if isinstance(payload, dict) else {}
    snapshot_config = payload.get("_effective_snapshot")
    snapshot_config = snapshot_config if isinstance(snapshot_config, dict) else {}
    dry_run = next(
        (config["dry_run"] for config in (result, snapshot_config, payload) if type(config.get("dry_run")) is bool),
        False,
    )
    if not job or getattr(job, "status", None) == "pending":
        dry_run = dry_run or getattr(task, "dry_run", False) is True
    status = getattr(job, "status", None)
    state = status if status in {"pending", "running", "done", "failed", "cancelled"} else "unknown"
    if status == "running" and not progress_heartbeat_fresh(job):
        return None
    if status == "failed" and getattr(job, "error", None) in {CANCELLED_BEFORE_START_ERROR, OPERATOR_CANCELLED_ERROR}:
        state = "cancelled"
    metrics = {}
    if authorized and status == "done":
        metrics = {key: _final_metrics(result, key, job_type) for key in ("collection", "analysis")}
    elif authorized and status in {"running", "failed", "cancelled"}:
        snap = current_attempt_snapshot(job)
        if snap:
            metrics = snap.get("records") or {}
            if not metrics and snap["first"] == 0 and snap["total"] == len(snap["items"]):
                phase = (
                    snap["phase"]
                    if snap["phase"] != "processing"
                    else ("collection" if job_type == "collect" else "analysis")
                )
                metrics[phase] = record_metrics(
                    [SimpleNamespace(id=r.get("source_id")) for r in snap["items"]], snap["items"], phase
                )
    task_payload = getattr(task, "payload", None)
    task_payload = task_payload if isinstance(task_payload, dict) else {}
    effective_payload = snapshot_config.get("task_payload")
    effective_payload = effective_payload if isinstance(effective_payload, dict) else task_payload
    collection_enabled = (
        job_type == "collect"
        or isinstance(result.get("collection"), dict)
        or "collection" in metrics
        or effective_payload.get("collect_before_analyze") is True
    )
    phases = [_phase("collection", metrics.get("collection"), state, dry_run=dry_run, disabled=not collection_enabled)]
    if job_type == "analyze":
        phases.append(_phase("analysis", metrics.get("analysis"), state, dry_run=dry_run))
    results = count(result.get("analyzed")) if authorized and status == "done" and not dry_run else None
    return {
        "phases": phases,
        "dry_run": dry_run,
        "results": results,
        "state": state,
        "error": state == "failed",
        "authorized": authorized,
    }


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
        metrics = ((current_attempt_snapshot(job) or {}).get("records") or {}).get(key) if job is not None else None
        if metrics and phase["state"] == "running" and not done:
            observed = _phase(key, metrics, "running")
            phase.update(percent=observed["percent"], processed=observed["processed"], total=observed["total"])
        if plan.get("dry_run"):
            phase.update(note="Проверочный запуск: модель не вызывается", percent=None)
        view["phases"].append(phase)
    return view
