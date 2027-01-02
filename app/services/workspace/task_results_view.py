"""Permission-scoped results view for tasks: conclusions, raw collected posts, and extensible sections."""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, time, timezone
from types import SimpleNamespace
from typing import Any, Literal
from urllib.parse import parse_qs, quote, urlsplit

from sqlalchemy import select, tuple_
from sqlalchemy.orm import selectinload

from app.core.database import async_session_maker
from app.core.permissions import get_current_user, has_permission
from app.core.pii import PIIError, decrypt_pii
from app.integrations.catalog.task_capabilities import Direction, ResourceKind
from app.integrations.task_resources import ResolutionIssue, resolve_task_resource
from app.models import AgentScenario, AIAnalytics, CollectedItem, CollectionCandidate, DigestRun, Platform, Source
from app.models.planner import TaskPlanRevision, TaskRun
from app.services.ai.analysis_render import (
    backfill_evidence_from_collected,
    collected_item_to_evidence,
    render_analysis,
    safe_original_url,
)
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from app.services.planner.canonical_tasks import task_service
from app.services.task_chat import _latest_definition, _may_view_scenario
from app.services.task_execution_plans import _permits, admitted_selection
from app.services.task_run_results import may_read_web_artifact
from app.services.task_source_eligibility import source_summary
from app.services.workspace.task_deal_results import MAX_REVIEWS, deal_review
from app.services.workspace.task_hub import _labels, may_edit_plan
from app.types import ActionType
from app.utils.date_parsing import universal_date_parser
from app.utils.enum_helpers import get_enum_value

_PLATFORM_LABELS = {
    "vk": "VK",
    "vkontakte": "VK",
    "telegram": "Telegram",
    "max": "MAX",
}

_MODE_LABELS = {
    "drive": "Файлы",
    "web": "Веб-исследование",
    "deal_review": "Сверка сделок и файлов",
    "analysis": "Анализ по сценарию",
    "collection": "Только сбор публикаций",
    "correspondence": "Переписка",
    "empty": "Результаты задачи",
}

logger = logging.getLogger(__name__)

POSTS_PAGE_SIZE = 10
MAX_POSTS_PAGE_SIZE = 50
_VK_VIDEO_REF_RE = re.compile(r"^(-?\d+)_(\d+)$")
_VK_VIDEO_PAGE_RE = re.compile(r"^https://(?:vk\.com|vkvideo\.ru)/video(-?\d+_\d+)(?:[/?#].*)?$")
_ALLOWED_VK_PLAYER_HOSTS = frozenset({"vk.com", "vkvideo.ru"})


def _sanitize_reaction_people(raw: Any, *, limit: int = 100) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str | None]] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        raw_name = entry.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        name = " ".join(raw_name.split())[:120]
        label = "Репост" if entry.get("label") == "Репост" else "Нравится"
        url = safe_original_url(entry.get("url"))
        dedup_key = (name, label, url)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        out.append({"name": name, "url": url, "label": label})
        if len(out) >= limit:
            break
    return out


def _run_source_binding(run: TaskRun, source_id: int) -> tuple[str, Any] | None:
    try:
        snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
        if not isinstance(snapshot, dict):
            return None
        plan = parse_execution_plan(json.dumps(snapshot["plan"], ensure_ascii=False, separators=(",", ":")))
        for binding in plan.bindings:
            selection = binding.selection()
            if selection.kind == ResourceKind.SOCIAL_SOURCE and selection.resource_id == source_id:
                return binding.capability, selection
        resources = snapshot.get("resources", [])
        if isinstance(resources, list):
            for item in resources:
                if not isinstance(item, dict):
                    continue
                selection = admitted_selection(item["selection"])
                if selection.kind == ResourceKind.SOCIAL_SOURCE and selection.resource_id == source_id:
                    return item["capability_id"], selection
    except (PIIError, ExecutionPlanError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return None


def _platform_label(raw_value: Any) -> str | None:
    if not raw_value:
        return None
    val = get_enum_value(raw_value)
    text = str(val).strip()
    if not text:
        return None
    return _PLATFORM_LABELS.get(text.casefold(), text)


def _utc_sort_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        parsed = universal_date_parser(value.strip())
        if parsed is not None:
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    return datetime.min.replace(tzinfo=timezone.utc)


def _discovered_source_link(platform, post):
    """Only offer public communities with a concrete address, never the author of a repost."""
    if post.get("content_type") == "comment":
        return None
    if platform == "vk":
        match = re.fullmatch(r"-([1-9]\d*)_\d+", str(post.get("external_id") or ""))
        if match:
            return f"/web/sources/new?platform=vk&source_type=group&external_id=club{match[1]}"
    if platform == "telegram":
        match = re.fullmatch(r"https://t\.me/([A-Za-z][A-Za-z0-9_]{3,31})/\d+", str(post.get("permalink") or ""))
        if match:
            return f"/web/sources/new?platform=telegram&source_type=channel&external_id={match[1]}"
    return None


def _evidence_dedup_keys(ev: dict[str, Any]) -> list[tuple[Any, ...]]:
    sid = ev.get("source_id")
    keys: list[tuple[Any, ...]] = []
    chash = ev.get("content_hash")
    if isinstance(chash, str) and chash:
        keys.append((sid, "hash", chash))
    ext = ev.get("external_id")
    if isinstance(ext, str) and ext:
        keys.append((sid, "ext", ext))
    url = ev.get("permalink")
    if isinstance(url, str) and url:
        keys.append((sid, "url", url))
    return keys


def _enrich_post_evidence_entry(
    ev: dict[str, Any],
    *,
    source_name: str | None = None,
    platform_label: str | None = None,
) -> dict[str, Any]:
    if ev.get("published_at") and not ev.get("published_dt"):
        parsed = universal_date_parser(ev["published_at"])
        if parsed is not None:
            ev["published_dt"] = parsed
    if source_name and not ev.get("source_name"):
        ev["source_name"] = source_name
    if platform_label and not ev.get("platform"):
        ev["platform"] = platform_label
    return ev


async def _resolve(session, identity, capability, selection):
    """Resolve stored-result source access without triggering external VK token refresh."""
    return await resolve_task_resource(
        session,
        tenant_id=identity[0],
        actor_id=identity[1],
        capability_id=capability,
        direction=Direction.READ,
        selection=selection,
        canonical_vk=True,
        allow_expired_vk=True,
    )


async def _run_allowed_sources(
    session,
    run: TaskRun,
    identity: tuple,
    cache: dict[tuple[Any, ...], bool],
    *,
    shared=False,
) -> set[int]:
    if not _permits(identity, "source", ActionType.VIEW):
        return set()

    allowed: set[int] = set()

    async def check(capability_id: str, selection) -> bool:
        # Only references from this exact receipt are projected below. Sharing
        # them never grants live access to the underlying account or source.
        if shared:
            return True
        key = (
            str(capability_id),
            str(selection.kind.value),
            int(selection.resource_id),
            selection.path,
            selection.credential_pin,
        )
        if key not in cache:
            resolved = await _resolve(session, identity, capability_id, selection)
            cache[key] = not isinstance(resolved, ResolutionIssue)
        return cache[key]

    try:
        snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
        if not isinstance(snapshot, dict):
            return set()
        plan = parse_execution_plan(json.dumps(snapshot["plan"], ensure_ascii=False, separators=(",", ":")))

        for binding in plan.bindings:
            selection = binding.selection()
            if selection.kind != ResourceKind.SOCIAL_SOURCE:
                continue
            if await check(binding.capability, selection):
                allowed.add(binding.resource_id)

        resources = snapshot.get("resources", [])
        if not isinstance(resources, list):
            return set()
        for item in resources:
            if not isinstance(item, dict):
                return set()
            selection = admitted_selection(item["selection"])
            if selection.kind != ResourceKind.SOCIAL_SOURCE:
                continue
            if await check(item["capability_id"], selection):
                allowed.add(selection.resource_id)
    except (PIIError, ExecutionPlanError, ValueError, KeyError, TypeError, AttributeError):
        return set()

    return allowed


async def _task_plan_summary(session, identity: tuple, row) -> dict[str, Any]:
    stored = await session.scalar(
        select(TaskPlanRevision)
        .where(TaskPlanRevision.tenant_id == row.tenant_id, TaskPlanRevision.task_id == row.id)
        .order_by(TaskPlanRevision.revision.desc())
        .limit(1)
    )
    if stored is None:
        return {
            "has_scenario": False,
            "is_collect_only": False,
            "is_correspondence": False,
            "scenario_name": "",
            "run_revision": None,
        }

    may_view_scenario = _may_view_scenario(identity[2]) and has_permission(
        get_current_user(), "agentscenario", ActionType.VIEW
    )
    try:
        plan, methodology = _latest_definition(stored)
        scenario_steps = [step for step in plan.steps if step.scenario_id is not None]
    except (ExecutionPlanError, PIIError, ValueError, KeyError, TypeError):
        return {
            "has_scenario": True,
            "is_collect_only": False,
            "is_correspondence": False,
            "scenario_name": "",
            "run_revision": None,
        }

    has_scenario = bool(scenario_steps)
    is_collect_only = bool(
        plan.steps and not scenario_steps and any(step.operation == "social.collect" for step in plan.steps)
    )
    is_correspondence = bool(
        plan.steps and any(step.operation.startswith(("mail.", "messages.")) for step in plan.steps)
    )
    run_revision = int(stored.revision) if getattr(stored, "revision", None) and plan.steps else None
    scenario_name = "Только собрать публикации" if is_collect_only else ""

    if scenario_steps and may_view_scenario:
        last_step = scenario_steps[-1]
        ref_id = int(last_step.scenario_id)
        snapshot = (methodology.get("scenarios") or {}).get(str(ref_id)) or {}
        fallback = str(snapshot.get("name") or last_step.name or "")
        sc_name = await session.scalar(
            select(AgentScenario.name).where(
                AgentScenario.tenant_id == identity[0],
                AgentScenario.id == ref_id,
            )
        )
        scenario_name = str(sc_name or fallback)

    return {
        "has_scenario": has_scenario,
        "is_collect_only": is_collect_only,
        "is_correspondence": is_correspondence,
        "scenario_name": scenario_name,
        "run_revision": run_revision,
    }


def _web_result(run, ref):
    """Only allow durable output fields. Earlier T71 citations enumerated all fetched pages."""
    from app.services.task_run_web import _evidence

    summary = str(ref.get("summary") or "")[:12000]
    cited = ref.get("citations") or []
    unused = ref.get("uncited") or []
    if not ref.get("method"):
        cited, unused, _ = _evidence(summary, cited)

    def links(rows):
        return [
            {key: link.get(key) for key in ("index", "title", "url", "content_hash", "fetched_at")}
            for link in rows
            if safe_original_url(link.get("url"))
        ]

    return {
        "run_id": run.id,
        "scenario_id": ref.get("scenario_id"),
        "method": ref.get("method") or "scenario",
        "summary": summary,
        "citations": links(cited),
        "uncited": links(unused),
        "fetched": ref.get("fetched", 0),
        "refused": ref.get("refused", 0),
        "refusals": [
            {"url": safe_original_url(item.get("url")), "code": item.get("code")} for item in ref.get("refusals", [])
        ],
        "uncertainty": ref.get("uncertainty", []),
        "discovery": ref.get("discovery", []),
        "is_stub": bool(ref.get("is_stub")),
        "text_truncated": bool(ref.get("text_truncated")),
    }


async def build_task_results_payload(
    session,
    identity: tuple,
    row,
    *,
    sort: str = "desc",
    can_edit: bool | None = None,
    run_id: int | None = None,
    include_deal_reviews: bool = False,
) -> dict[str, Any]:
    """Build the permission-checked task results projection using an active DB session."""
    (item,) = await task_service.project_for_actor([row], session, identity, authoritative=True)
    sort_mode = "desc"
    reverse_order = sort_mode == "desc"

    plan_info = await _task_plan_summary(session, identity, row)
    if can_edit is None:
        can_edit = await may_edit_plan(session, row, identity)

    run_query = select(TaskRun).where(
        TaskRun.tenant_id == row.tenant_id,
        TaskRun.task_id == row.id,
        TaskRun.admitted_inputs_encrypted != "",
    )
    if run_id is not None:
        run_query = run_query.where(TaskRun.id == run_id)
    runs = list(await session.scalars(run_query.order_by(TaskRun.effective_at.asc(), TaskRun.id.asc())))

    can_view_source = _permits(identity, "source", ActionType.VIEW)
    can_view_analytics = _permits(identity, "aianalytics", ActionType.VIEW)
    can_view_digest = _permits(identity, "digestrun", ActionType.VIEW)

    resolution_cache: dict[tuple[Any, ...], bool] = {}
    has_denied_artifacts = False
    allowed_all_sources: set[int] = set()

    analysis_refs: list[tuple[TaskRun, int, set[int]]] = []
    digest_refs: list[tuple[TaskRun, int, set[int]]] = []
    collected_refs: list[tuple[TaskRun, int, set[int]]] = []
    correspondence_refs: list[dict[str, Any]] = []
    web_refs: list[dict[str, Any]] = []
    deal_runs: dict[int, TaskRun] = {}

    shared = await task_service.shares_results(session, row, identity)
    for run in runs:
        allowed_run_sources = await _run_allowed_sources(session, run, identity, resolution_cache, shared=shared)
        allowed_all_sources.update(allowed_run_sources)
        artifacts = (run.result or {}).get("artifacts") or {}
        if not isinstance(artifacts, dict):
            continue
        for references in artifacts.values():
            if not isinstance(references, list):
                continue
            for ref in references:
                if not isinstance(ref, dict):
                    continue
                kind = ref.get("kind")
                if include_deal_reviews and kind in {"crm_summary", "crm_connection_result"}:
                    if (
                        can_view_source
                        and kind == "crm_summary"
                        and ref.get("entity_kind") == "deal"
                        and "list_files" in (run.result.get("steps") or {})
                    ):
                        deal_runs[run.id] = run
                    continue
                if kind in {"web_search", "web_coverage", "web_analysis"}:
                    if not may_read_web_artifact(run, identity, kind):
                        has_denied_artifacts = True
                    elif kind == "web_analysis":
                        web_refs.append(_web_result(run, ref))
                    continue
                if kind == "message_group":
                    msg_ids = ref.get("message_ids") if isinstance(ref.get("message_ids"), list) else []
                    correspondence_refs.append(
                        {
                            "run_id": run.id,
                            "run_effective_at": run.effective_at,
                            "message_count": len(msg_ids),
                        }
                    )
                    continue
                if kind in {"triage_summary", "triage_thread"}:
                    continue
                raw_source_ids = ref.get("source_ids")
                source_ids = (
                    {sid for sid in raw_source_ids if type(sid) is int} if isinstance(raw_source_ids, list) else set()
                )
                ref_id = ref.get("id")
                if type(ref_id) is not int or not source_ids or not source_ids.issubset(allowed_run_sources):
                    has_denied_artifacts = True
                    continue
                if kind == "analysis":
                    if not can_view_analytics:
                        has_denied_artifacts = True
                        continue
                    analysis_refs.append((run, ref_id, source_ids))
                elif kind == "digest":
                    if not can_view_digest:
                        has_denied_artifacts = True
                        continue
                    digest_refs.append((run, ref_id, source_ids))
                elif kind == "collected":
                    if not can_view_source:
                        has_denied_artifacts = True
                        continue
                    collected_refs.append((run, ref_id, source_ids))

    excluded_collected_ids: set[int] = set()
    excluded_collected_hashes: set[tuple[int | None, str]] = set()
    excluded_collected_externals: set[tuple[int | None, str]] = set()
    for run in runs:
        raw_excluded = (run.result or {}).get("excluded_collected") if isinstance(run.result, dict) else None
        if not isinstance(raw_excluded, list):
            continue
        for entry in raw_excluded:
            if type(entry) is int:
                excluded_collected_ids.add(entry)
            elif isinstance(entry, dict):
                if type(entry.get("id")) is int:
                    excluded_collected_ids.add(entry["id"])
                sid = entry.get("source_id") if type(entry.get("source_id")) is int else None
                chash = entry.get("content_hash")
                ext_id = entry.get("external_id")
                if isinstance(chash, str) and chash:
                    excluded_collected_hashes.add((sid, chash))
                if isinstance(ext_id, str) and ext_id:
                    excluded_collected_externals.add((sid, ext_id))

    def _is_excluded_collected(ev: dict[str, Any], default_source_id: int | None = None) -> bool:
        ev_id = ev.get("id")
        if type(ev_id) is int and ev_id in excluded_collected_ids:
            return True
        sid = ev.get("source_id") if type(ev.get("source_id")) is int else default_source_id
        chash = ev.get("content_hash")
        if (
            isinstance(chash, str)
            and chash
            and ((sid, chash) in excluded_collected_hashes or (None, chash) in excluded_collected_hashes)
        ):
            return True
        ext_val = ev.get("external_id")
        if ext_val is not None:
            ext_str = str(ext_val).strip()
            if ext_str and (
                (sid, ext_str) in excluded_collected_externals or (None, ext_str) in excluded_collected_externals
            ):
                return True
        return False

    analytics_rows_by_id: dict[int, AIAnalytics] = {}
    if analysis_refs and allowed_all_sources:
        a_ids = tuple({ref_id for _, ref_id, _ in analysis_refs})
        rows_iter = await session.scalars(
            select(AIAnalytics).where(
                AIAnalytics.tenant_id == identity[0],
                AIAnalytics.id.in_(a_ids),
                AIAnalytics.source_id.in_(tuple(allowed_all_sources)),
            )
        )
        for a_row in rows_iter:
            analytics_rows_by_id[a_row.id] = a_row

    digest_rows_by_id: dict[int, DigestRun] = {}
    if digest_refs:
        d_ids = tuple({ref_id for _, ref_id, _ in digest_refs})
        rows_iter = await session.scalars(
            select(DigestRun).where(
                DigestRun.tenant_id == identity[0],
                DigestRun.id.in_(d_ids),
            )
        )
        for d_row in rows_iter:
            digest_rows_by_id[d_row.id] = d_row

    collected_rows_by_id: dict[int, CollectedItem] = {}
    if collected_refs and allowed_all_sources:
        c_ids = tuple({ref_id for _, ref_id, _ in collected_refs})
        rows_iter = await session.scalars(
            select(CollectedItem).where(
                CollectedItem.tenant_id == identity[0],
                CollectedItem.id.in_(c_ids),
                CollectedItem.source_id.in_(tuple(allowed_all_sources)),
            )
        )
        for c_row in rows_iter:
            collected_rows_by_id[c_row.id] = c_row

    # Also resolve any missing evidence items by content_hash for stored analyses
    missing_hashes: set[str] = set()
    missing_sources: set[int] = set()
    known_hash_keys = {
        (c_row.source_id, c_row.content_hash) for c_row in collected_rows_by_id.values() if c_row.content_hash
    }
    pre_rendered: dict[int, dict[str, Any]] = {}
    for a_id, a_row in analytics_rows_by_id.items():
        display = render_analysis(a_row.summary_data)
        pre_rendered[a_id] = display
        for ev in display.get("post_evidence") or []:
            chash = ev.get("content_hash") if isinstance(ev, dict) else None
            sid = ev.get("source_id") if isinstance(ev, dict) and type(ev.get("source_id")) is int else a_row.source_id
            if isinstance(chash, str) and chash and (sid, chash) not in known_hash_keys and sid in allowed_all_sources:
                missing_hashes.add(chash)
                missing_sources.add(sid)

    extra_collected_by_key: dict[tuple[int, str], CollectedItem] = {}
    if not shared and missing_hashes and missing_sources:
        extra_rows = await session.scalars(
            select(CollectedItem).where(
                CollectedItem.tenant_id == identity[0],
                CollectedItem.source_id.in_(tuple(missing_sources)),
                CollectedItem.content_hash.in_(tuple(missing_hashes)),
            )
        )
        for c_row in extra_rows:
            if c_row.content_hash:
                extra_collected_by_key.setdefault((c_row.source_id, c_row.content_hash), c_row)

    # Load source + platform display info for all referenced sources
    needed_source_ids = set(allowed_all_sources)
    needed_source_ids.update(a_row.source_id for a_row in analytics_rows_by_id.values())
    needed_source_ids.update(c_row.source_id for c_row in collected_rows_by_id.values())
    source_meta: dict[int, dict[str, Any]] = {}
    if needed_source_ids:
        src_rows = list(
            await session.scalars(
                select(Source).where(
                    Source.tenant_id == identity[0],
                    Source.id.in_(tuple(needed_source_ids)),
                )
            )
        )
        platform_ids = {s.platform_id for s in src_rows if getattr(s, "platform_id", None) is not None}
        platforms_by_id: dict[int, Platform] = {}
        if platform_ids:
            for plat in await session.scalars(select(Platform).where(Platform.id.in_(tuple(platform_ids)))):
                platforms_by_id[plat.id] = plat
        for src in src_rows:
            plat = platforms_by_id.get(src.platform_id)
            plat_type = str(get_enum_value(plat.platform_type)).casefold() if plat is not None else ""
            source_meta[src.id] = {
                **source_summary(src.name, getattr(src, "source_type", None)),
                "platform_label": _platform_label(plat.platform_type if plat is not None else None)
                or (plat.name if plat is not None else None),
                "vk_reactions": plat_type in ("vk", "vkontakte"),
                "platform_key": "vk" if plat_type == "vkontakte" else plat_type,
            }

    run_collected: dict[int, list[CollectedItem]] = {}
    collected_item_run_meta: dict[int, tuple[int, datetime | None]] = {}
    for run, ref_id, source_ids in collected_refs:
        c_row = collected_rows_by_id.get(ref_id)
        if c_row is None or c_row.source_id not in source_ids:
            continue
        run_collected.setdefault(run.id, []).append(c_row)
        collected_item_run_meta[c_row.id] = (run.id, run.effective_at)

    used_collected_ids: set[int] = set()
    conclusions: list[dict[str, Any]] = []
    seen_analysis_ids: set[int] = set()

    for run, ref_id, source_ids in analysis_refs:
        if ref_id in seen_analysis_ids:
            continue
        a_row = analytics_rows_by_id.get(ref_id)
        if a_row is None or a_row.source_id not in source_ids:
            continue
        seen_analysis_ids.add(ref_id)

        s_info = source_meta.get(a_row.source_id, {})
        source_name = s_info.get("name")
        display = render_analysis(a_row.summary_data, source_name=source_name)
        evidence_list = list(display.get("post_evidence") or [])

        run_items_for_source = [c_row for c_row in run_collected.get(run.id, []) if c_row.source_id == a_row.source_id]
        candidate_items = list(run_items_for_source)
        seen_candidate_ids = {c_row.id for c_row in candidate_items}
        for ev in evidence_list:
            chash = ev.get("content_hash") if isinstance(ev, dict) else None
            if isinstance(chash, str) and chash:
                extra = extra_collected_by_key.get((a_row.source_id, chash))
                if extra is not None and extra.id not in seen_candidate_ids:
                    candidate_items.append(extra)
                    seen_candidate_ids.add(extra.id)

        backfill_evidence_from_collected(evidence_list, candidate_items)

        raw_posts: list[dict[str, Any]] = []
        seen_post_keys: set[tuple[Any, ...]] = set()
        platform_lbl = s_info.get("platform_label") or _platform_label(display["source_metadata"].get("platform"))

        for ev in evidence_list:
            if not isinstance(ev, dict):
                continue
            item_copy = dict(ev)
            _enrich_post_evidence_entry(item_copy, source_name=source_name, platform_label=platform_lbl)
            raw_posts.append(item_copy)
            seen_post_keys.update(_evidence_dedup_keys(item_copy))

        candidate_by_hash = {c.content_hash: c.id for c in candidate_items if getattr(c, "content_hash", None)}
        candidate_by_ext = {
            str(c.external_id): c.id for c in candidate_items if getattr(c, "external_id", None) is not None
        }
        filtered_raw_posts: list[dict[str, Any]] = []
        for ev in raw_posts:
            matched_id = None
            if ev.get("content_hash") in candidate_by_hash:
                matched_id = candidate_by_hash[ev["content_hash"]]
            elif ev.get("external_id") is not None and str(ev.get("external_id")).strip() in candidate_by_ext:
                matched_id = candidate_by_ext[str(ev.get("external_id")).strip()]
            if matched_id is not None:
                used_collected_ids.add(matched_id)
                if type(ev.get("id")) is not int:
                    ev["id"] = matched_id
            if type(ev.get("source_id")) is not int:
                ev["source_id"] = a_row.source_id
            if not _is_excluded_collected(ev, default_source_id=a_row.source_id):
                filtered_raw_posts.append(ev)
        raw_posts = filtered_raw_posts

        for c_row in run_items_for_source:
            used_collected_ids.add(c_row.id)
            if c_row.id in excluded_collected_ids:
                continue
            projected = collected_item_to_evidence(
                c_row,
                source_name=source_name,
                platform=platform_lbl,
            )
            keys = _evidence_dedup_keys(projected)
            if keys and any(k in seen_post_keys for k in keys):
                continue
            if _is_excluded_collected(projected, default_source_id=c_row.source_id):
                continue
            raw_posts.append(projected)
            seen_post_keys.update(keys)

        raw_posts.sort(
            key=lambda p: (
                _utc_sort_dt(p.get("published_dt") or p.get("published_at") or run.effective_at),
                str(p.get("external_id") or p.get("id") or ""),
            ),
            reverse=reverse_order,
        )

        analyzed_at = (
            universal_date_parser(display["analysis_metadata"].get("analysis_timestamp"))
            or getattr(a_row, "created_at", None)
            or run.effective_at
        )
        return_target = f"/web/tasks/{row.id}/results"
        analytics_url = f"/web/analytics/{a_row.id}?return_to={quote(return_target, safe='')}"
        sort_dt = _utc_sort_dt(analyzed_at or run.effective_at or a_row.analysis_date)

        conclusions.append(
            {
                "kind": "analysis",
                "id": a_row.id,
                "run_id": run.id,
                "run_effective_at": run.effective_at,
                "analysis_date": a_row.analysis_date,
                "analyzed_at": analyzed_at,
                "window_start": universal_date_parser(display["content_window_start"]),
                "window_end": universal_date_parser(display["content_window_end"]),
                "source_id": a_row.source_id,
                "source_name": source_name
                or display["source_metadata"].get("source_name")
                or f"Источник #{a_row.source_id}",
                "platform_key": s_info.get("platform_key") or "",
                "platform_label": platform_lbl or "Не сохранена",
                "vk_reactions": bool(s_info.get("vk_reactions")),
                "display": display,
                "display_title": display["display_title"],
                "analysis_summary": display["analysis_summary"],
                "sentiment": display["sentiment"],
                "overall_mood": display["overall_mood"],
                "main_topics": display["main_topics"],
                "highlights": display["highlights"],
                "coverage": display["coverage"],
                "content_statistics": display["content_statistics"],
                "metrics_legacy": display["metrics_legacy"],
                "analytics_url": analytics_url,
                "raw_posts": raw_posts,
                "raw_posts_count": len(raw_posts),
                "_sort_dt": sort_dt,
            }
        )

    conclusions.sort(key=lambda c: (c["_sort_dt"], c["id"]), reverse=reverse_order)

    digests: list[dict[str, Any]] = []
    seen_digest_ids: set[int] = set()
    for run, ref_id, source_ids in digest_refs:
        if ref_id in seen_digest_ids:
            continue
        d_row = digest_rows_by_id.get(ref_id)
        if d_row is None:
            continue
        seen_digest_ids.add(ref_id)
        digest_items = [c_row for c_row in run_collected.get(run.id, []) if c_row.source_id in source_ids]
        raw_digest_posts = []
        for c_row in digest_items:
            used_collected_ids.add(c_row.id)
            s_info = source_meta.get(c_row.source_id, {})
            raw_digest_posts.append(
                collected_item_to_evidence(
                    c_row,
                    source_name=s_info.get("name"),
                    platform=s_info.get("platform_label"),
                )
            )
        raw_digest_posts.sort(
            key=lambda p: (_utc_sort_dt(p.get("published_dt") or p.get("published_at")), str(p.get("id") or "")),
            reverse=reverse_order,
        )
        sort_dt = _utc_sort_dt(run.effective_at or getattr(d_row, "created_at", None) or d_row.period_end)
        digests.append(
            {
                "kind": "digest",
                "id": d_row.id,
                "run_id": run.id,
                "run_effective_at": run.effective_at,
                "period": d_row.period,
                "period_start": d_row.period_start,
                "period_end": d_row.period_end,
                "channel": d_row.channel,
                "status": d_row.status,
                "content": d_row.content or "",
                "raw_posts": raw_digest_posts,
                "raw_posts_count": len(raw_digest_posts),
                "_sort_dt": sort_dt,
            }
        )
    digests.sort(key=lambda d: (d["_sort_dt"], d["id"]), reverse=reverse_order)

    collected_items: list[dict[str, Any]] = []
    for c_row in collected_rows_by_id.values():
        if c_row.id in excluded_collected_ids:
            continue
        s_info = source_meta.get(c_row.source_id, {})
        run_id_val, run_eff_at = collected_item_run_meta.get(c_row.id, (getattr(c_row, "run_id", None), None))
        projected = collected_item_to_evidence(
            c_row,
            source_name=s_info.get("name"),
            platform=s_info.get("platform_label"),
        )
        if _is_excluded_collected(projected, default_source_id=c_row.source_id):
            continue
        projected["run_id"] = run_id_val
        projected["run_effective_at"] = run_eff_at
        projected["_sort_dt"] = _utc_sort_dt(
            projected.get("published_dt")
            or projected.get("published_at")
            or getattr(c_row, "created_at", None)
            or run_eff_at
        )
        collected_items.append(projected)

    collected_items.sort(key=lambda p: (p["_sort_dt"], int(p.get("id") or 0)), reverse=reverse_order)
    unanalyzed_items = [ev for ev in collected_items if ev.get("id") not in used_collected_ids]
    correspondence_refs.sort(
        key=lambda group: (_utc_sort_dt(group["run_effective_at"]), group["run_id"]),
        reverse=True,
    )

    from app.services.file_workspace.drive_tasks import drive_summaries

    drive_reviews = await drive_summaries(session, identity, row, runs) if include_deal_reviews else []
    reviews = []
    for run in list(deal_runs.values())[-MAX_REVIEWS:][::-1]:
        try:
            review = await deal_review(session, identity, row, run)
        except (PIIError, PermissionError, ExecutionPlanError, ValueError, KeyError, TypeError, AttributeError):
            continue
        if review:
            reviews.append(review)
    web_refs.reverse()
    if drive_reviews and not (web_refs or conclusions or digests or collected_items or correspondence_refs or reviews):
        mode = "drive"
    elif reviews and not (web_refs or conclusions or digests or collected_items or correspondence_refs):
        mode = "deal_review"
    elif web_refs and not (conclusions or digests or collected_items or correspondence_refs):
        mode = "web"
    elif plan_info["has_scenario"]:
        mode = "analysis"
    elif plan_info["is_collect_only"]:
        mode = "collection"
    elif conclusions or digests:
        mode = "analysis"
    elif collected_items:
        mode = "collection"
    elif plan_info["is_correspondence"] or correspondence_refs:
        mode = "correspondence"
    else:
        mode = "empty"

    sections: list[dict[str, Any]] = []
    if web_refs:
        sections.append({"kind": "web_research", "title": _MODE_LABELS["web"], "items": web_refs})
    if mode == "analysis":
        if conclusions:
            sections.append(
                {
                    "kind": "social_conclusions",
                    "title": "Результаты анализа",
                    "items": conclusions,
                }
            )
        if digests:
            sections.append(
                {
                    "kind": "social_digests",
                    "title": "Сводные дайджесты",
                    "items": digests,
                }
            )
        if unanalyzed_items:
            sections.append(
                {
                    "kind": "social_unanalyzed",
                    "title": "Собранные публикации без анализа",
                    "items": unanalyzed_items,
                }
            )
    elif mode == "collection":
        if collected_items:
            sections.append(
                {
                    "kind": "social_collection",
                    "title": "Собранные публикации",
                    "items": collected_items,
                }
            )
        if conclusions:
            sections.append(
                {
                    "kind": "social_conclusions",
                    "title": "Сохранённые выводы",
                    "items": conclusions,
                }
            )
    elif mode == "correspondence":
        sections.append(
            {
                "kind": "correspondence",
                "title": "Переписка",
                "items": correspondence_refs,
            }
        )

    platform_labels: list[str] = []
    platform_entries: list[dict[str, str]] = []
    seen_platform_entries: set[tuple[str, str]] = set()
    source_names: list[str] = []
    sources: list[dict[str, str]] = []
    for source_id, meta in source_meta.items():
        p_lbl = meta.get("platform_label")
        p_key = meta.get("platform_key") or ""
        s_name = meta.get("name")
        if p_lbl and p_lbl not in platform_labels:
            platform_labels.append(p_lbl)
        if (p_key or p_lbl) and (p_key, p_lbl or "") not in seen_platform_entries:
            seen_platform_entries.add((p_key, p_lbl or ""))
            platform_entries.append({"key": p_key, "label": p_lbl or p_key})
        if meta.get("source_type") == "search":
            continue
        if s_name and s_name not in source_names:
            source_names.append(s_name)
        if can_view_source and source_id in allowed_all_sources and s_name:
            sources.append({key: meta[key] for key in ("name", "source_type", "source_type_label")})

    # Attach details only to posts already admitted by the task/source checks above.
    surfaces = [(entry["run_id"], post) for entry in conclusions + digests for post in entry["raw_posts"]]
    surfaces.extend((post["run_id"], post) for post in collected_items)
    post_keys = {
        (post.get("source_id"), str(post["external_id"]))
        for _, post in surfaces
        if post.get("source_id") in allowed_all_sources and post.get("external_id")
    }
    people_by_post: dict[tuple, list[dict]] = {}
    if not shared and can_view_source and post_keys:
        people = await session.scalars(
            select(CollectionCandidate)
            .where(
                CollectionCandidate.tenant_id == identity[0],
                tuple_(
                    CollectionCandidate.source_id,
                    CollectionCandidate.evidence["post_external_id"].as_string(),
                ).in_(tuple(post_keys)),
                CollectionCandidate.kind == "person",
                CollectionCandidate.discovered_by == "collection",
                CollectionCandidate.evidence["lane"].as_string().in_(("likes", "reposts")),
            )
            .order_by(CollectionCandidate.id.desc())
        )
        for person in people:
            evidence = person.evidence or {}
            key = (person.source_id, str(evidence.get("post_external_id") or ""))
            platform_key = source_meta.get(person.source_id, {}).get("platform_key")
            if (
                key not in post_keys
                or not platform_key
                or person.platform != platform_key
                or evidence.get("lane") not in {"likes", "reposts"}
            ):
                continue
            people_by_post.setdefault(key, []).append(
                {
                    "name": person.name or person.external_id,
                    "url": safe_original_url(person.url),
                    "label": "Репост" if evidence["lane"] == "reposts" else "Нравится",
                }
            )
    comments_by_post: dict[tuple, list[dict]] = {}
    if can_view_source:
        for material_run_id, comments in run_collected.items():
            for comment in comments:
                parent_id = str(getattr(comment, "parent_external_id", None) or "")
                if (
                    getattr(comment, "content_type", None) == "comment"
                    and parent_id
                    and (comment.source_id, parent_id) in post_keys
                ):
                    comments_by_post.setdefault((material_run_id, comment.source_id, parent_id), []).append(
                        collected_item_to_evidence(comment)
                    )
        for comments in comments_by_post.values():
            comments.sort(
                key=lambda comment: (_utc_sort_dt(comment.get("published_at")), str(comment.get("id") or "")),
                reverse=True,
            )
    post_metrics_people: dict[tuple, list[dict]] = {}
    if can_view_source:
        for c_row in (*collected_rows_by_id.values(), *extra_collected_by_key.values()):
            if c_row.source_id not in allowed_all_sources or not getattr(c_row, "external_id", None):
                continue
            raw_metrics = getattr(c_row, "metrics", None)
            if not isinstance(raw_metrics, dict) or not raw_metrics.get("reaction_people"):
                continue
            sanitized = _sanitize_reaction_people(raw_metrics.get("reaction_people"))
            if sanitized:
                post_metrics_people.setdefault((c_row.source_id, str(c_row.external_id)), sanitized)

    for material_run_id, post in surfaces:
        key = (post.get("source_id"), str(post.get("external_id") or ""))
        if can_view_source:
            merged_people = _sanitize_reaction_people([*post_metrics_people.get(key, []), *people_by_post.get(key, [])])
        else:
            merged_people = []
        post["reaction_people"] = merged_people
        post["saved_comments"] = comments_by_post.get((material_run_id, *key), [])
        platform_key = source_meta.get(post.get("source_id"), {}).get("platform_key")
        if (
            can_view_source
            and post.get("source_id") in allowed_all_sources
            and source_meta.get(post["source_id"], {}).get("source_type") == "search"
            and _permits(identity, "source", ActionType.CREATE)
        ):
            post["add_source_url"] = _discovered_source_link(platform_key, post)
        is_vk_post = bool(
            not shared
            and can_view_source
            and platform_key == "vk"
            and post.get("source_id") in allowed_all_sources
            and post.get("external_id")
            and post.get("content_type") != "comment"
        )
        metrics = post.get("metrics") if isinstance(post.get("metrics"), dict) else {}
        reactions_count = metrics.get("reactions") if "reactions" in metrics else metrics.get("likes")
        comments_count = metrics.get("comments")
        post["can_lazy_reactions"] = bool(is_vk_post and not post["reaction_people"] and reactions_count != 0)
        post["can_lazy_comments"] = bool(is_vk_post and not post["saved_comments"] and comments_count != 0)

    last_run_at = runs[-1].effective_at if runs else None

    all_terminal_runs = all(getattr(run, "status", None) in {"done", "failed", "cancelled", "skipped"} for run in runs)
    # A run-filtered view cannot prove task-wide deletion eligibility: the deletion
    # service locks and checks every run of the task. Suppress those controls here
    # and leave them on the ordinary task-wide view.
    can_delete_analysis = bool(
        run_id is None
        and can_edit
        and not has_denied_artifacts
        and all_terminal_runs
        and _permits(identity, "aianalytics", ActionType.DELETE)
    )
    can_delete_collected = bool(
        run_id is None
        and can_edit
        and not has_denied_artifacts
        and all_terminal_runs
        and _permits(identity, "collecteditem", ActionType.VIEW)
        and _permits(identity, "collecteditem", ActionType.DELETE)
    )

    return {
        "task": {
            **item.model_dump(),
            **_labels(item),
            "href": f"/web/tasks/{item.id}",
            "edit_href": f"/web/tasks/{item.id}?edit=1#task-editor-summary",
            "has_scenario": plan_info["has_scenario"],
            "is_collect_only": plan_info["is_collect_only"],
            "scenario_name": plan_info["scenario_name"],
            "run_revision": plan_info["run_revision"],
            "platform_label": ", ".join(platform_labels),
            "platforms": platform_entries,
            "source_names": source_names,
            "sources": sources,
            "can_edit": bool(can_edit),
        },
        "can_delete_analysis": can_delete_analysis,
        "can_delete_collected": can_delete_collected,
        "can_delete_results": bool(
            (mode == "analysis" and can_delete_analysis)
            or (mode == "collection" and plan_info["is_collect_only"] and can_delete_collected)
        ),
        "mode": mode,
        "mode_label": _MODE_LABELS.get(mode, _MODE_LABELS["empty"]),
        "sort": sort_mode,
        "run_count": len(runs),
        "last_run_at": last_run_at,
        "has_denied_artifacts": has_denied_artifacts,
        "conclusions": conclusions,
        "digests": digests,
        "collected_items": collected_items,
        "unanalyzed_items": unanalyzed_items,
        "web_research": web_refs,
        "drive_reviews": drive_reviews,
        "deal_reviews": reviews,
        "deal_reviews_limited": bool(reviews) and len(deal_runs) > MAX_REVIEWS,
        "correspondence_groups": correspondence_refs,
        "sections": sections,
    }


def _displayed_run_ids(payload: dict[str, Any]) -> set[int]:
    """Runs whose authorized material is rendered on the initial results page."""
    mode = payload.get("mode")
    ids: set[int] = set()

    def add(entry: Any) -> None:
        if isinstance(entry, dict) and type(entry.get("run_id")) is int:
            ids.add(entry["run_id"])

    for entry in payload.get("web_research") or []:
        add(entry)
    for entry in payload.get("drive_reviews") or []:
        add(entry)
    for entry in payload.get("deal_reviews") or []:
        add(entry)
    if mode == "analysis":
        for key in ("conclusions", "digests"):
            for entry in payload.get(key) or []:
                add(entry)
        for post in (payload.get("unanalyzed_items") or [])[:POSTS_PAGE_SIZE]:
            add(post)
    elif mode == "collection":
        for entry in payload.get("conclusions") or []:
            add(entry)
        for post in (payload.get("collected_items") or [])[:POSTS_PAGE_SIZE]:
            add(post)
    return ids


async def task_results_payload(task_id: int, *, sort: str = "desc", run_id: int | None = None) -> dict[str, Any]:
    """Load task and return its authorized results view.

    When run_id is supplied, the view proves that this terminal run belongs to
    this authorized task and that its authorized material is actually rendered
    before exposing any run-specific acknowledgement data.
    """
    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.VIEW)
        row = await task_service._task(session, task_id, identity)
        if run_id is not None:
            matched = await session.scalar(
                select(TaskRun.id).where(
                    TaskRun.tenant_id == row.tenant_id,
                    TaskRun.task_id == row.id,
                    TaskRun.id == run_id,
                    TaskRun.status == "done",
                    TaskRun.admitted_inputs_encrypted != "",
                )
            )
            if matched is None:
                raise ValueError("run_unavailable")
        payload = await build_task_results_payload(
            session, identity, row, sort=sort, run_id=run_id, include_deal_reviews=True
        )
        if run_id is not None and run_id not in _displayed_run_ids(payload):
            raise ValueError("run_unavailable")
        return payload


async def selected_run_displayed(session, identity: tuple, task_id: int, run_id: int) -> bool:
    """Whether the selected run has authorized material actually rendered in results."""
    try:
        row = await task_service._task(session, task_id, identity)
        payload = await build_task_results_payload(session, identity, row, run_id=run_id, include_deal_reviews=True)
        return run_id in _displayed_run_ids(payload)
    except (
        PIIError,
        ExecutionPlanError,
        PermissionError,
        LookupError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return False


def _find_admitted_post(payload: dict[str, Any], *, source_id: int, external_id: str) -> dict[str, Any] | None:
    posts = [
        post for entry in payload.get("conclusions", []) + payload.get("digests", []) for post in entry["raw_posts"]
    ]
    posts.extend(payload.get("collected_items", []))
    for post in posts:
        if (
            post.get("source_id") == source_id
            and str(post.get("external_id") or "") == external_id
            and post.get("content_type") != "comment"
        ):
            return post
    return None


def slice_task_results_posts(
    payload: dict[str, Any],
    *,
    list_kind: Literal["conclusion", "digest", "unanalyzed", "collected"],
    ref_id: int | None = None,
    offset: int = 0,
    limit: int = POSTS_PAGE_SIZE,
    selected_run_id: int | None = None,
) -> dict[str, Any]:
    """Slice one admitted results post list for incremental pagination."""
    if offset < 0 or limit < 1 or limit > MAX_POSTS_PAGE_SIZE:
        raise ValueError("invalid_pagination")

    if list_kind == "conclusion":
        if ref_id is None:
            raise ValueError("conclusion_ref_required")
        entry = next((item for item in payload.get("conclusions", []) if item.get("id") == ref_id), None)
        if entry is None:
            raise LookupError("conclusion_not_found")
        all_posts = entry.get("raw_posts") or []
        prefix = f"conclusion-{ref_id}-"
        show_source_badge = False
    elif list_kind == "digest":
        if ref_id is None:
            raise ValueError("digest_ref_required")
        entry = next((item for item in payload.get("digests", []) if item.get("id") == ref_id), None)
        if entry is None:
            raise LookupError("digest_not_found")
        all_posts = entry.get("raw_posts") or []
        prefix = f"digest-{ref_id}-"
        show_source_badge = True
    elif list_kind == "unanalyzed":
        all_posts = payload.get("unanalyzed_items") or []
        prefix = "unanalyzed-"
        show_source_badge = True
        ref_id = None
    elif list_kind == "collected":
        all_posts = payload.get("collected_items") or []
        prefix = "collected-"
        show_source_badge = True
        ref_id = None
    else:
        raise ValueError("invalid_list_kind")

    items = all_posts[offset : offset + limit]
    total = len(all_posts)
    next_offset = offset + len(items)
    remaining = max(0, total - next_offset)
    return {
        "task": payload["task"],
        "mode": payload.get("mode", ""),
        "can_delete_results": payload.get("can_delete_results", False),
        "can_delete_collected": payload.get("can_delete_collected", False),
        "posts": items,
        "start_index": offset,
        "total_posts": total,
        "next_offset": next_offset,
        "remaining_posts": remaining,
        "has_more": remaining > 0,
        "page_size": limit,
        "evidence_group_prefix": prefix,
        "show_source_badge": show_source_badge,
        "posts_list_kind": list_kind,
        "posts_ref_id": ref_id,
        "selected_run_id": selected_run_id,
        "is_posts_page_fragment": True,
    }


async def task_results_posts_page(
    task_id: int,
    *,
    list_kind: Literal["conclusion", "digest", "unanalyzed", "collected"],
    ref_id: int | None = None,
    offset: int = 0,
    limit: int = POSTS_PAGE_SIZE,
    sort: str = "desc",
    run_id: int | None = None,
) -> dict[str, Any]:
    """Load task and return one paginated slice of an admitted results post list."""
    payload = await task_results_payload(task_id, sort=sort, run_id=run_id)
    return slice_task_results_posts(
        payload,
        list_kind=list_kind,
        ref_id=ref_id,
        offset=offset,
        limit=limit,
        selected_run_id=run_id,
    )


def _safe_vk_player_url(raw: Any) -> str | None:
    """Allow only HTTPS VK/VKVideo `video_ext.php` player URLs with `oid` and `id`."""
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if (
        not value
        or len(value) > 2048
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)
        or "\\" in value
    ):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    host = (parsed.hostname or "").rstrip(".").casefold()
    if (
        parsed.scheme != "https"
        or host not in _ALLOWED_VK_PLAYER_HOSTS
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or parsed.path != "/video_ext.php"
    ):
        return None
    query = parse_qs(parsed.query)
    if not (query.get("oid") and query["oid"][0].strip() and query.get("id") and query["id"][0].strip()):
        return None
    return value


def _find_admitted_video_attachment(post: dict[str, Any], video_ref: str) -> dict[str, Any] | None:
    for att in post.get("attachments") or []:
        if not isinstance(att, dict) or att.get("type") != "video":
            continue
        page = att.get("page")
        if not isinstance(page, str):
            continue
        matched = _VK_VIDEO_PAGE_RE.match(page)
        if matched and matched.group(1) == video_ref:
            return att
    return None


async def _resolve_vk_source_access(
    session, identity: tuple, row, source_id: int
) -> tuple[Any, Source | None, str | None]:
    """Resolve active VK access binding and Source row for a task run source."""
    runs = list(
        await session.scalars(
            select(TaskRun)
            .where(
                TaskRun.tenant_id == row.tenant_id,
                TaskRun.task_id == row.id,
                TaskRun.admitted_inputs_encrypted != "",
            )
            .order_by(TaskRun.effective_at.desc(), TaskRun.id.desc())
        )
    )
    binding: tuple[str, Any] | None = None
    for run in runs:
        binding = _run_source_binding(run, source_id)
        if binding is not None:
            break
    if binding is None:
        return None, None, "Не удалось подключиться к VK. Проверьте подключение ВКонтакте в настройках."
    capability_id, selection = binding
    resolved = await resolve_task_resource(
        session,
        tenant_id=identity[0],
        actor_id=identity[1],
        capability_id=capability_id,
        direction=Direction.READ,
        selection=selection,
        canonical_vk=True,
        allow_expired_vk=False,
    )
    if isinstance(resolved, ResolutionIssue) or selection.vk_access is None:
        return None, None, "Не удалось подключиться к VK. Проверьте подключение ВКонтакте в настройках."

    source = await session.scalar(
        select(Source)
        .where(Source.tenant_id == identity[0], Source.id == source_id)
        .options(selectinload(Source.platform))
    )
    if source is None or source.platform is None:
        raise LookupError("source_unavailable")
    plat_type = str(get_enum_value(source.platform.platform_type) or "").casefold()
    if plat_type not in {"vk", "vkontakte"}:
        return None, None, "Подгрузка доступна только для публикаций ВКонтакте."
    return selection.vk_access, source, None


async def fetch_task_post_engagement(
    task_id: int,
    *,
    source_id: int,
    external_id: str,
    kind: Literal["reactions", "comments"],
    limit: int = 100,
) -> dict[str, Any]:
    """Return saved or lazily fetched VK reactions/comments for an admitted task result post."""
    from app.services.collection.adapters.vk import VKCollectionAdapter
    from app.services.collection.pages import CollectionProviderError
    from app.services.social.factory import get_social_client
    from app.services.social.vk_client import VKSelectedRequestError
    from app.services.social.vk_connections import VKConnectionDenied
    from app.services.social.vk_task_access import vk_task_access_scope

    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.VIEW)
        if not _permits(identity, "source", ActionType.VIEW):
            raise PermissionError("source_view_required")
        row = await task_service._task(session, task_id, identity)
        payload = await build_task_results_payload(session, identity, row)
        admitted_post = _find_admitted_post(payload, source_id=source_id, external_id=external_id)
        if admitted_post is None:
            raise LookupError("post_not_in_task_results")

        if kind == "reactions" and admitted_post.get("reaction_people"):
            return {
                "status": "ok",
                "kind": "reactions",
                "source": "saved",
                "items": admitted_post["reaction_people"],
                "partial": True,
                "message": None,
            }
        if kind == "comments" and admitted_post.get("saved_comments"):
            return {
                "status": "ok",
                "kind": "comments",
                "source": "saved",
                "items": admitted_post["saved_comments"],
                "partial": True,
                "message": None,
            }

        if not await task_service.can_run(session, row, identity):
            raise PermissionError("task_run_denied")
        vk_access, source, unavailable_message = await _resolve_vk_source_access(session, identity, row, source_id)
        if unavailable_message or vk_access is None or source is None:
            return {
                "status": "unavailable",
                "kind": kind,
                "source": "live",
                "items": [],
                "partial": False,
                "message": unavailable_message,
            }

        try:
            with vk_task_access_scope(
                vk_access,
                tenant_id=identity[0],
                actor_id=identity[1],
                canonical_read=True,
            ):
                client = get_social_client(source.platform)
                adapter = VKCollectionAdapter(client)
                post_ref = {"external_id": external_id}
                if kind == "reactions":
                    likes_page = None
                    reposts_page = None
                    likes_ok = False
                    reposts_ok = False
                    try:
                        likes_page = await adapter.fetch_likes(post_ref, limit=limit, cursor=None)
                        likes_ok = True
                    except (VKConnectionDenied, VKSelectedRequestError, CollectionProviderError, Exception) as exc:
                        logger.warning(
                            "lazy_vk_likes_failed task_id=%s source_id=%s err=%s",
                            task_id,
                            source_id,
                            type(exc).__name__,
                        )
                    try:
                        reposts_page = await adapter.fetch_reposts(post_ref, limit=min(limit, 50), cursor=None)
                        reposts_ok = True
                    except (VKConnectionDenied, VKSelectedRequestError, CollectionProviderError, Exception) as exc:
                        logger.warning(
                            "lazy_vk_reposts_failed task_id=%s source_id=%s err=%s",
                            task_id,
                            source_id,
                            type(exc).__name__,
                        )

                    if not likes_ok and not reposts_ok:
                        return {
                            "status": "error",
                            "kind": "reactions",
                            "source": "live",
                            "items": [],
                            "partial": False,
                            "message": "Не удалось загрузить данные из VK. Проверьте доступ к источнику или попробуйте позже.",
                        }

                    raw_people: list[dict[str, Any]] = []
                    seen_keys: set[tuple[str, str]] = set()
                    for lane_label, page in (("Нравится", likes_page), ("Репост", reposts_page)):
                        if page is None:
                            continue
                        for person in getattr(page, "items", ()) or ():
                            if not isinstance(person, dict):
                                continue
                            ext = str(person.get("external_id") or "")
                            raw_name = person.get("name") or ext
                            if not isinstance(raw_name, str) or not raw_name.strip():
                                continue
                            dedup = (lane_label, ext or raw_name.strip())
                            if dedup in seen_keys:
                                continue
                            seen_keys.add(dedup)
                            raw_people.append(
                                {
                                    "name": " ".join(raw_name.split())[:120],
                                    "url": safe_original_url(person.get("url")),
                                    "label": lane_label,
                                }
                            )
                            if len(raw_people) >= limit:
                                break
                        if len(raw_people) >= limit:
                            break
                    partial = bool(
                        (likes_page is not None and getattr(likes_page, "next_cursor", None))
                        or (reposts_page is not None and getattr(reposts_page, "next_cursor", None))
                    )
                    return {
                        "status": "ok",
                        "kind": "reactions",
                        "source": "live",
                        "items": raw_people,
                        "partial": partial,
                        "message": None,
                    }

                comments_page = await adapter.fetch_comments(post_ref, limit=limit, cursor=None)
                comments = [
                    collected_item_to_evidence(SimpleNamespace(**comment_dict))
                    for comment_dict in (getattr(comments_page, "items", ()) or ())
                    if isinstance(comment_dict, dict)
                ]
                comments.sort(
                    key=lambda comment: (
                        _utc_sort_dt(comment.get("published_at")),
                        str(comment.get("external_id") or comment.get("id") or ""),
                    ),
                    reverse=True,
                )
                return {
                    "status": "ok",
                    "kind": "comments",
                    "source": "live",
                    "items": comments,
                    "partial": bool(getattr(comments_page, "next_cursor", None)),
                    "message": None,
                }
        except (VKConnectionDenied, VKSelectedRequestError, CollectionProviderError, Exception) as exc:
            logger.warning(
                "lazy_vk_engagement_failed task_id=%s source_id=%s kind=%s err=%s",
                task_id,
                source_id,
                kind,
                type(exc).__name__,
            )
            message = (
                "VK ограничил доступ к комментариям этого поста (ошибка 212)."
                if isinstance(exc, VKSelectedRequestError) and "comments_denied" in str(exc)
                else "Не удалось загрузить данные из VK. Проверьте доступ к источнику или попробуйте позже."
            )
            return {
                "status": "error",
                "kind": kind,
                "source": "live",
                "items": [],
                "partial": False,
                "message": message,
            }


async def resolve_task_post_video_player(
    task_id: int,
    *,
    source_id: int,
    external_id: str,
    video: str,
) -> dict[str, Any]:
    """Resolve an embeddable VK player URL on demand for an admitted task result video."""
    from app.services.collection.adapters.vk import VKCollectionAdapter
    from app.services.collection.pages import CollectionProviderError
    from app.services.social.factory import get_social_client
    from app.services.social.vk_client import VKSelectedRequestError
    from app.services.social.vk_connections import VKConnectionDenied
    from app.services.social.vk_task_access import vk_task_access_scope

    matched = _VK_VIDEO_REF_RE.match((video or "").strip())
    if not matched:
        raise ValueError("invalid_video_ref")
    owner_id = int(matched.group(1))
    video_id = int(matched.group(2))
    video_ref = f"{owner_id}_{video_id}"

    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.VIEW)
        if not _permits(identity, "source", ActionType.VIEW):
            raise PermissionError("source_view_required")
        row = await task_service._task(session, task_id, identity)
        payload = await build_task_results_payload(session, identity, row)
        admitted_post = _find_admitted_post(payload, source_id=source_id, external_id=external_id)
        if admitted_post is None:
            raise LookupError("post_not_in_task_results")
        attachment = _find_admitted_video_attachment(admitted_post, video_ref)
        if attachment is None:
            raise LookupError("video_not_in_post")
        fallback_page = attachment.get("page")

        if not await task_service.can_run(session, row, identity):
            raise PermissionError("task_run_denied")
        vk_access, source, unavailable_message = await _resolve_vk_source_access(session, identity, row, source_id)
        if unavailable_message or vk_access is None or source is None:
            return {
                "status": "unavailable",
                "page": fallback_page,
                "message": "Не удалось получить встроенный плеер VK.",
            }

        try:
            with vk_task_access_scope(
                vk_access,
                tenant_id=identity[0],
                actor_id=identity[1],
                canonical_read=True,
            ):
                client = get_social_client(source.platform)
                adapter = VKCollectionAdapter(client)
                raw_player = await adapter.fetch_video_player(owner_id=owner_id, video_id=video_id)
                safe_player = _safe_vk_player_url(raw_player)
                if safe_player:
                    return {
                        "status": "ok",
                        "player": safe_player,
                        "page": fallback_page,
                    }
        except (VKConnectionDenied, VKSelectedRequestError, CollectionProviderError, Exception) as exc:
            logger.warning(
                "lazy_vk_video_failed task_id=%s source_id=%s err=%s",
                task_id,
                source_id,
                type(exc).__name__,
            )

        return {
            "status": "unavailable",
            "page": fallback_page,
            "message": "Не удалось получить встроенный плеер VK.",
        }
