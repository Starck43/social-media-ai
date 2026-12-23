"""Pre-T100 form input adapter used only by historical writer and rollback tests."""

from __future__ import annotations

import re
from typing import Any

from fastapi import Request

from app.models.managers.agent_task_manager import AgentTaskManager
from app.services.collection.intent import (
    COLLECTION_JOB_TYPES,
    CollectionIntentError,
    apply_collection,
    collection_error_message,
)
from app.services.monitoring.selection import SelectionError, build_selection_payload
from app.types import AgentActionType, BotTriggerType
from app.utils.date_parsing import parse_date
from tests.shared.legacy_task_inputs import build_dates_payload


def _split_names(raw: str) -> list[str]:
    """Split a comma/space separated username string into a clean list.

    Tokenisation only: case and order are preserved and a leading `@` is
    removed, because the stored identity, not the typed spelling, is what the
    runtime compares. Validation belongs to the selection writer.
    """
    return [n.strip().lstrip("@") for n in raw.replace(",", " ").split() if n.strip()]


def _split_phrases(raw: str) -> list[str]:
    """Split a comma separated phrase string, keeping spaces inside a phrase."""
    return [" ".join(value.split()) for value in (raw or "").split(",") if value.strip()]


def _can_manage_job_retention(request: Request) -> bool:
    """Only active workspace administrators and owners manage retention policy."""
    perms = getattr(request.state, "web_perms", None)
    return bool(perms and (perms.is_owner or perms.workspace_role in {"owner", "admin"}))


def _normalize_web_job_type(job_type: str) -> str:
    """Map legacy web submissions to the unified social analysis task."""
    return "analyze" if job_type in ("collect", "analyze") else job_type


# The analysis targets a task payload carries (param_registry.PAYLOAD_PARAMS):
# the scenario's analysis types say *what kind* of target matters, the task
# says *which* brands/hashtags/… to aim at.
TARGET_KEYS = ("brands", "competitors", "hashtags", "influencer_names", "topic_list")

# The task's selection keys, written only through `apply_selection`.
_SELECTION_KEYS = ("tracked_users", "keywords_list", "keywords_match")


def apply_selection(payload: dict, tracked_users: str, keywords: list[str], keywords_match: str) -> None:
    """Normalise the task's selection into `payload` in place.

    Selection belongs to the task, and every reader of it is the runtime's
    `selection` module, so the stored form is exactly what that module parses
    (`platform:external_id`). A malformed identity raises `SelectionError`:
    the task must fail to save, not save a filter that quietly selects nothing.
    """
    # The payload is being built here, not merged into what the task stored:
    # absent fields must not resurrect values the operator just cleared.
    existing = {key: value for key, value in payload.items() if key not in _SELECTION_KEYS}
    try:
        merged = build_selection_payload(
            tracked_users=_split_names(tracked_users),
            keywords=list(dict.fromkeys(keywords)),
            keywords_match=keywords_match or "any",
            existing=existing,
        )
    except SelectionError:
        raise ValueError("Проверьте «Отслеживаемые авторы»: укажите платформу и id, например vk:123456") from None
    # The form owns its fields: clearing one clears it, so the payload is
    # replaced by the writer's result rather than merged key by key here.
    payload.clear()
    payload.update(merged)


def _split_targets(raw: str) -> list[str]:
    """Split a comma separated target string, keeping spaces inside a name.

    `_split_names` splits on spaces too — right for usernames, wrong for
    "Coca Cola" — so targets are commas only.
    """
    return [v.strip() for v in (raw or "").split(",") if v.strip()]


def _apply_targets(payload: dict, targets: dict[str, str]) -> None:
    """Write the form's target fields into the payload, authoritatively.

    The edit page always submits every target input (hidden ones keep their
    value), so a filled field sets its key and an emptied one drops it. Dropping
    rather than storing `[]` keeps a cleared target out of the payload
    altogether, where `extract_target_values` would still inject it into the
    prompt as an empty list.
    """
    for key in TARGET_KEYS:
        values = _split_targets(targets.get(key, ""))
        if values:
            payload[key] = values
        else:
            payload.pop(key, None)


# The collection intent is a task-owned block (see
# `app/services/collection/intent.py`); the form only splits strings and fills
# the fields, the parser stays the single validator. A hidden
# `collection_configured` marker field tells the handlers the form actually
# carried the block: a save from an older client (or an API caller posting only
# the legacy fields) must not silently rewrite it.


def _split_intent_phrases(raw: str) -> list[str]:
    """Split the collection phrase fields; one phrase per comma or line."""
    return [" ".join(part.split()) for part in re.split(r"[,\n]", raw or "") if part.strip()]


def _collection_block(
    job_type: str,
    *,
    people: str,
    communities: str,
    discovery_queries: str,
    discovery_queries_match: str,
    discovery_city: str,
    discovery_city_id: str,
    queries: str,
    queries_match: str,
    content_types: list[str],
    engagement_types: list[str],
    limit: str,
    comments_max_per_post: str,
    comments_total: str,
    candidates_limit: str,
    candidates_confirm: str,
    date_window: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build and validate `payload["collection"]` from the form fields.

    Raises `ValueError` with a bounded message when the parser rejects a known
    value: a bad save must not stage a population the operator did not ask for.
    Returns an empty dict for every job type that does not collect, so the
    caller can drop a stale block when the task type changes. The block is
    written through the shared writer (`apply_collection`), so the web form
    stores exactly the shape the CLI, API and chat tools store.
    """
    if job_type not in COLLECTION_JOB_TYPES:
        return {}
    if not content_types:
        raise ValueError("Что собирать: отметьте записи, комментарии или оба типа")

    raw: dict[str, Any] = {
        "content_types": [value.strip().lower() for value in content_types if value.strip()],
    }
    if engagement_types:
        raw["engagement_types"] = [value.strip().lower() for value in engagement_types if value.strip()]
    if limit.strip():
        raw["limit"] = limit.strip()
    if queries.strip():
        raw["queries"] = _split_intent_phrases(queries)
    raw["queries_match"] = (queries_match or "").strip()
    if people == "on" or communities == "on" or discovery_queries.strip() or discovery_city.strip():
        discovery: dict[str, Any] = {
            "people": people == "on",
            "communities": communities == "on",
            "queries": _split_intent_phrases(discovery_queries),
            "queries_match": (discovery_queries_match or "").strip(),
        }
        if discovery_city.strip():
            city_block: dict[str, Any] = {"name": discovery_city.strip()}
            city_id = (discovery_city_id or "").strip()
            if city_id:
                city_block["id"] = city_id
            discovery["city"] = city_block
        raw["discovery"] = discovery
    if comments_max_per_post.strip() or comments_total.strip():
        raw["comments"] = {}
        if comments_max_per_post.strip():
            raw["comments"]["max_per_post"] = comments_max_per_post.strip()
        if comments_total.strip():
            raw["comments"]["total"] = comments_total.strip()
    if candidates_limit.strip() or (candidates_confirm or "").strip():
        raw["candidates"] = {}
        if candidates_limit.strip():
            raw["candidates"]["limit"] = candidates_limit.strip()
        if (candidates_confirm or "").strip():
            raw["candidates"]["confirm"] = candidates_confirm.strip()
    if date_window:
        raw["date_window"] = {
            "start": date_window.get("start_date"),
            "end": date_window.get("end_date"),
        }

    try:
        written = apply_collection({}, raw, job_type=job_type)
    except CollectionIntentError as exc:
        raise ValueError(collection_error_message(str(exc))) from None
    return written["collection"]


def _build_trigger_config(
    trigger_type: str,
    keywords: str,
    match: str,
    usernames: str,
    threshold: str,
    direction: str,
    baseline_hours: str,
    spike_multiplier: str,
) -> dict:
    """The `trigger_config` dict the selected trigger type's own fields describe.

    Only the active type's keys are collected — the other types' fields are
    submitted anyway (they share the modal), so a hidden keyword list must not
    leak into a SENTIMENT_THRESHOLD rule.
    """
    if trigger_type == "KEYWORD_MATCH":
        cfg: dict = {"match": match if match in ("any", "all") else "any"}
        keywords_list = _split_names(keywords)
        if keywords_list:
            cfg["keywords"] = keywords_list
        return cfg
    if trigger_type == "USER_MENTION":
        usernames_list = _split_names(usernames)
        return {"usernames": usernames_list} if usernames_list else {}
    if trigger_type == "SENTIMENT_THRESHOLD":
        cfg = {"direction": direction if direction in ("below", "above") else "below"}
        try:
            cfg["threshold"] = float(threshold) if threshold else 0.5
        except ValueError:
            cfg["threshold"] = 0.5
        return cfg
    if trigger_type == "ACTIVITY_SPIKE":
        cfg = {}
        try:
            cfg["baseline_period_hours"] = int(baseline_hours) if baseline_hours else 24
        except ValueError:
            cfg["baseline_period_hours"] = 24
        try:
            cfg["spike_multiplier"] = float(spike_multiplier) if spike_multiplier else 3.0
        except ValueError:
            cfg["spike_multiplier"] = 3.0
        return cfg
    return {}


def _payload_from_form(
    job_type,
    start_date,
    end_date,
    digest_period=None,
    digest_group_by=None,
    digest_time_breakdown=False,
    retention_success_hours=24,
    retention_failure_hours=24,
    window_type="fixed",
) -> dict:
    """The flat payload keys a task of this type needs.

    For collect/analyze a `cli_dates.start_date` is mandatory: without it a
    fresh source has no lower bound and the first run drains the whole history
    from the first post. Web-launched jobs use the default skip-repeat policy.

    For digest: `period` (day/week/month), `group_by` axis, and
    `time_breakdown` flag are stored in payload so the scheduled run uses
    the operator's preference.
    """
    job_type = _normalize_web_job_type(job_type)
    if job_type == "prune":
        from app.jobs.lifecycle import retention_policy

        payload = {
            "mode": "job_history",
            "success_hours": retention_success_hours,
            "failure_hours": retention_failure_hours,
        }
        if retention_policy(payload) is None:
            raise ValueError("Срок хранения должен быть целым числом от 1 до 8760 часов")
        return payload
    payload: dict = {}
    if AgentTaskManager.requires_sources(job_type) and window_type != "rolling":
        start = parse_date(start_date)
        if start is None:
            raise ValueError("Укажите дату начала сбора контента — иначе первый запуск вытянет всё с первого поста")
        end = parse_date(end_date)
        payload.update(build_dates_payload(start, end, force_refresh=False))
        payload["force_reanalyze"] = False
        payload["collect_before_analyze"] = True
    elif AgentTaskManager.requires_sources(job_type) and window_type == "rolling":
        payload.pop("cli_dates", None)
    if job_type == "digest":
        payload.pop("task_plan", None)
        if digest_period and digest_period in ("day", "week", "month"):
            payload["period"] = digest_period
        if digest_group_by:
            payload["group_by"] = digest_group_by
        if digest_time_breakdown:
            payload["time_breakdown"] = True
    return payload


def _task_plan_from_form(
    goal,
    platforms,
    source_scope,
    source_ids,
    scenario_id,
    job_type,
    cron_expr,
    payload,
    window_type,
    rolling_days,
    trigger_timezone="",
    vk_access_raw="",
    existing_vk_access=None,
    compose_digest=False,
    digest_window_type="rolling",
    digest_rolling_days=7,
    digest_start_date="",
    digest_end_date="",
    digest_group_by="themes",
    digest_time_breakdown=False,
    include_collection=True,
) -> dict | None:
    """Build the additive canonical plan from the current task form."""
    if source_scope == "legacy":
        return None
    from app.services.task_plans import TaskPlanError, parse_task_plan, task_plan_block

    if source_scope not in {"selected", "discovery", "all"}:
        raise TaskPlanError("Выберите область источников задачи")
    selected_ids = source_ids if source_scope == "selected" else []
    collection_input = dict(payload.get("collection") or {})
    if window_type == "rolling":
        window = {"type": "rolling", "days": rolling_days}
        collection_input.pop("date_window", None)
    else:
        cli_dates = payload.get("cli_dates") if isinstance(payload.get("cli_dates"), dict) else {}
        window = {"type": "fixed", "start": cli_dates.get("start_date"), "end": cli_dates.get("end_date")}
    trigger = {"type": "once"} if cron_expr == "@once" else {"type": "schedule", "cron": cron_expr}
    selection_raw = vk_access_raw.strip() if isinstance(vk_access_raw, str) else ""
    if selection_raw:
        import json

        try:
            vk_access = json.loads(selection_raw)
        except (TypeError, ValueError):
            raise TaskPlanError("Некорректно выбрано подключение ВКонтакте") from None
    else:
        vk_access = existing_vk_access
        if vk_access is None:
            vk_access = (payload.get("task_plan") or {}).get("vk_access")
    if trigger["type"] == "schedule" and trigger_timezone.strip():
        trigger["timezone"] = trigger_timezone.strip()
    raw = {
        "version": 2 if compose_digest else 1,
        "goal": goal.strip() or None,
        "platforms": list(dict.fromkeys(platforms or ["vk"])),
        "source_scope": source_scope,
        "source_ids": selected_ids,
        "collection": collection_input,
        "window": window,
        "scenario_id": scenario_id,
        "trigger": trigger,
    }
    if vk_access is not None:
        raw["vk_access"] = vk_access
    if compose_digest:
        if job_type != "analyze":
            raise TaskPlanError("A digest pipeline requires an analysis task")
        if digest_window_type == "fixed":
            digest_window = {"type": "fixed", "start": digest_start_date or None, "end": digest_end_date or None}
        else:
            digest_window = {"type": "rolling", "days": digest_rolling_days}
        raw["pipeline"] = {"stages": (["collect"] if include_collection else []) + ["analyze", "digest"]}
        raw["digest"] = {
            "window": digest_window,
            "group_by": digest_group_by or "themes",
            "time_breakdown": digest_time_breakdown is True or digest_time_breakdown == "true",
        }
    return task_plan_block(parse_task_plan(raw))


def _trigger_and_action_fields(
    job_type: str,
    trigger_type: str,
    trigger_keywords: str,
    trigger_match: str,
    trigger_usernames: str,
    trigger_threshold: str,
    trigger_direction: str,
    trigger_baseline_hours: str,
    trigger_spike_multiplier: str,
    action_type: str,
    rate_limit_per_hour: str,
    cooldown_seconds: str,
) -> dict:
    """The model columns (not payload) an analyze task carries.

    No-op for every other job type — the fields are only rendered for
    `analyze`. Explicitly (re)setting guards lets the operator clear them: an
    update that omits the key keeps the old value, which is what the "merge into
    payload" rule is *not* meant to apply to.
    """
    fields: dict = {}
    if job_type != "analyze":
        return fields

    trigger = BotTriggerType.get_by_name(trigger_type) if trigger_type else None
    fields["trigger_type"] = trigger
    fields["trigger_config"] = (
        _build_trigger_config(
            trigger_type,
            trigger_keywords,
            trigger_match,
            trigger_usernames,
            trigger_threshold,
            trigger_direction,
            trigger_baseline_hours,
            trigger_spike_multiplier,
        )
        or None
    )

    fields["action_type"] = AgentActionType.get_by_name(action_type) if action_type else None
    try:
        fields["rate_limit_per_hour"] = int(rate_limit_per_hour) if rate_limit_per_hour else None
        fields["cooldown_seconds"] = int(cooldown_seconds) if cooldown_seconds else None
    except ValueError:
        fields["rate_limit_per_hour"] = None
        fields["cooldown_seconds"] = None
    return fields


async def _check_task_sources(source_ids: list[int], tenant_id: int, task_id: int | None = None) -> None:
    """Reject source ids that are missing or belong to another workspace.

    The m2m link table has no tenant column, so a raw POST could otherwise
    attach somebody else's source to this task and make the job read it. A
    task-scoped query lane (`owner_task_id`) may only be linked to the task that
    owns it — it is not a pickable source for anyone else.

    A *missing* id is the stale-form case: the page was rendered before another
    tab (or another member) deleted that source. Refusing it by name is what
    keeps the save honest — without it the task update commits `is_active=True`
    and only the link write fails, leaving an active task with no links, which
    the runtime reads as "all active sources".
    """
    from app.models import Source

    if not source_ids:
        return
    sources = {s.id: s for s in await Source.objects.filter(id__in=source_ids)}
    missing = sorted(set(source_ids) - set(sources))
    if missing:
        raise ValueError(
            f"Источник(и) {', '.join(map(str, missing))} больше не существует — обновите страницу и выберите источники заново"
        )
    foreign = sorted(sid for sid, s in sources.items() if s.tenant_id != tenant_id)
    if foreign:
        raise ValueError(f"Источник(и) {', '.join(map(str, foreign))} принадлежат другому воркспейсу")
    stolen = sorted(sid for sid, s in sources.items() if s.owner_task_id is not None and s.owner_task_id != task_id)
    if stolen:
        raise ValueError(f"Источник(и) {', '.join(map(str, stolen))} принадлежат поиску другой задачи")
