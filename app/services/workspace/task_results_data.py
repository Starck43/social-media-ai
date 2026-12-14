"""Bounded, permission-checked, JSON-safe task results projection for API v2, CLI, and agent tools."""

from __future__ import annotations

import math
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from app.core.database import async_session_maker
from app.models.planner import TaskRun
from app.services.planner.canonical_tasks import task_service
from app.services.workspace.task_results_view import build_task_results_payload
from app.types import ActionType

_MAX_SUMMARY_CHARS = 4000
_MAX_TEXT_CHARS = 1500
_MAX_POST_EVIDENCE = 30
_MAX_HIGHLIGHTS = 20
_MAX_TOPICS = 20


def _clip_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _to_json_safe(value: Any) -> Any:
    """Convert dates, tuples, decimals, etc. into strict JSON-serializable primitives."""
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_to_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _to_json_safe(v) for k, v in value.items()}
    return str(value)


def _compact_post(post: dict[str, Any], *, analyzed: bool | None = None) -> dict[str, Any]:
    raw_media = post.get("media_urls") if isinstance(post.get("media_urls"), list) else []
    media_urls = [url for url in raw_media if isinstance(url, str) and url][:20]
    metrics = post.get("metrics") if isinstance(post.get("metrics"), dict) else {}
    safe_metrics = {
        str(k): _to_json_safe(v)
        for k, v in metrics.items()
        if k in {"reactions", "likes", "comments", "shares", "reposts", "views"}
    }
    entry: dict[str, Any] = {
        "id": post.get("id") if type(post.get("id")) is int else None,
        "external_id": str(post["external_id"]) if post.get("external_id") is not None else None,
        "source_id": post.get("source_id") if type(post.get("source_id")) is int else None,
        "source_name": _clip_text(post.get("source_name"), 200),
        "platform": _clip_text(post.get("platform"), 64),
        "author_name": _clip_text(post.get("author_name"), 200),
        "published_at": _to_json_safe(post.get("published_at") or post.get("published_dt")),
        "permalink": _clip_text(post.get("permalink"), 500),
        "text": _clip_text(post.get("text") or post.get("excerpt"), _MAX_TEXT_CHARS),
        "metrics": safe_metrics,
        "media_urls": media_urls,
    }
    if analyzed is not None:
        entry["analyzed"] = analyzed
    return entry


def _post_dedup_key(post: dict[str, Any]) -> tuple[Any, ...]:
    if type(post.get("id")) is int:
        return ("id", post["id"])
    return ("ext", post.get("source_id"), post.get("external_id") or post.get("permalink") or "")


async def task_results_data(
    task_id: int,
    *,
    run_id: int | None = None,
    limit: int = 20,
    include_posts: bool = True,
) -> dict[str, Any]:
    """Read bounded, JSON-safe conclusions, post evidence, collected posts, and digests for a task."""
    if type(task_id) is not int or task_id <= 0:
        raise ValueError("invalid_task_id")
    if run_id is not None and (type(run_id) is not int or run_id <= 0):
        raise ValueError("invalid_run_id")
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("invalid_limit")
    if type(include_posts) is not bool:
        raise ValueError("invalid_include_posts")

    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.VIEW)
        row = await task_service._task(session, task_id, identity)
        if run_id is not None:
            owned_run = await session.scalar(
                select(TaskRun.id).where(
                    TaskRun.tenant_id == identity[0],
                    TaskRun.task_id == row.id,
                    TaskRun.id == run_id,
                )
            )
            if owned_run is None:
                raise ValueError("run_unavailable")
        payload = await build_task_results_payload(session, identity, row, sort="desc")

    raw_web = payload.get("web_research") or []
    raw_conclusions = payload.get("conclusions") or []
    raw_digests = payload.get("digests") or []
    raw_collected = payload.get("collected_items") or []
    raw_unanalyzed = payload.get("unanalyzed_items") or []

    if run_id is not None:
        raw_web = [entry for entry in raw_web if entry.get("run_id") == run_id]
        raw_conclusions = [c for c in raw_conclusions if c.get("run_id") == run_id]
        raw_digests = [d for d in raw_digests if d.get("run_id") == run_id]
        raw_collected = [p for p in raw_collected if p.get("run_id") == run_id]
        raw_unanalyzed = [p for p in raw_unanalyzed if p.get("run_id") == run_id]

    analyses: list[dict[str, Any]] = []
    analyzed_post_keys: set[tuple[Any, ...]] = set()
    all_posts: list[dict[str, Any]] = []
    seen_post_keys: set[tuple[Any, ...]] = set()

    for c in raw_conclusions[:limit]:
        raw_posts = c.get("raw_posts") if isinstance(c.get("raw_posts"), list) else []
        ev_out: list[dict[str, Any]] = []
        for post in raw_posts[:_MAX_POST_EVIDENCE]:
            if not isinstance(post, dict):
                continue
            compact = _compact_post(post)
            ev_out.append(compact)
            key = _post_dedup_key(compact)
            analyzed_post_keys.add(key)
            if include_posts and key not in seen_post_keys:
                seen_post_keys.add(key)
                all_posts.append({**compact, "analyzed": True})

        for post in raw_posts[_MAX_POST_EVIDENCE:]:
            if not isinstance(post, dict):
                continue
            compact = _compact_post(post)
            key = _post_dedup_key(compact)
            analyzed_post_keys.add(key)
            if include_posts and key not in seen_post_keys:
                seen_post_keys.add(key)
                all_posts.append({**compact, "analyzed": True})

        topics = [str(t) for t in (c.get("main_topics") or []) if isinstance(t, str) and t.strip()][:_MAX_TOPICS]
        highlights = [_clip_text(h, 400) for h in (c.get("highlights") or []) if isinstance(h, str) and h.strip()][
            :_MAX_HIGHLIGHTS
        ]

        analyses.append(
            {
                "id": c.get("id"),
                "run_id": c.get("run_id"),
                "analysis_date": _to_json_safe(c.get("analysis_date")),
                "analyzed_at": _to_json_safe(c.get("analyzed_at")),
                "source_id": c.get("source_id"),
                "source_name": _clip_text(c.get("source_name"), 200),
                "platform": _clip_text(c.get("platform_label"), 64),
                "title": _clip_text(c.get("display_title"), 300),
                "summary": _clip_text(c.get("analysis_summary"), _MAX_SUMMARY_CHARS),
                "sentiment": _to_json_safe(c.get("sentiment")),
                "overall_mood": _clip_text(c.get("overall_mood"), 200),
                "main_topics": topics,
                "highlights": [h for h in highlights if h],
                "coverage": _to_json_safe(c.get("coverage")),
                "post_evidence": ev_out,
            }
        )

    if include_posts:
        for post in raw_collected + raw_unanalyzed:
            if not isinstance(post, dict):
                continue
            compact = _compact_post(post)
            key = _post_dedup_key(compact)
            if key in seen_post_keys:
                continue
            seen_post_keys.add(key)
            all_posts.append({**compact, "analyzed": key in analyzed_post_keys})

    digests = [
        {
            "id": d.get("id"),
            "run_id": d.get("run_id"),
            "period_start": _to_json_safe(d.get("period_start")),
            "period_end": _to_json_safe(d.get("period_end")),
            "content": _clip_text(d.get("content"), _MAX_SUMMARY_CHARS),
        }
        for d in raw_digests[:limit]
    ]

    task_meta = payload.get("task") or {}
    return _to_json_safe(
        {
            "task_id": task_id,
            "title": _clip_text(task_meta.get("title"), 300) or "",
            "mode": str(payload.get("mode") or "empty"),
            "scenario_name": _clip_text(task_meta.get("scenario_name"), 200) or "",
            "has_denied_artifacts": bool(payload.get("has_denied_artifacts")),
            "web_research": raw_web[:limit],
            "analyses": analyses,
            "collected_posts": all_posts[:limit] if include_posts else [],
            "digests": digests,
            "total_analyses": len(raw_conclusions),
            "total_posts": len(all_posts) if include_posts else 0,
        }
    )
