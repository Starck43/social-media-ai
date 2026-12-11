"""Pure stored-data rendering: missing metrics never masquerade as measured zero."""

from __future__ import annotations

import ipaddress
import math
import re
from typing import Any, Iterable
from urllib.parse import urlsplit

_MEDIA_TYPES = {
    "photo": "image",
    "image": "image",
    "video": "video",
    "video_file": "video",
    "audio": "audio",
    "audio_message": "audio",
    "voice": "audio",
}
_MEDIA_LABELS = {"image": "Изображение", "video": "Видео", "audio": "Аудио", "unknown": "Вложение"}


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def metric_number(value: Any) -> float | None:
    """Finite nonnegative counts/scores only; bool is not a measured number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _is_public_host(host: str | None) -> bool:
    if not host:
        return False
    cleaned = host.rstrip(".").lower()
    if not cleaned or cleaned == "api.telegram.org" or cleaned == "localhost":
        return False
    if cleaned.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        address = ipaddress.ip_address(cleaned)
    except ValueError:
        return "." in cleaned
    return bool(address.is_global)


def safe_original_url(value: Any) -> str | None:
    """Only an explicitly saved HTTP(S) original, never a synthesized post URL."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
        or "\\" in value
    ):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or parsed.password:
            return None
        parsed.port
        if not _is_public_host(parsed.hostname):
            return None
    except ValueError:
        return None
    return value


# Provider media CDNs whose links require their query string to remain fetchable
# (mirrors `app.utils.content_attachments._PROVIDER_MEDIA_HOSTS`, P8-T52 owner choice B).
_PROVIDER_MEDIA_HOSTS = ("userapi.com", "vkuser.net")


def _is_provider_media_host(host: str | None) -> bool:
    if not host:
        return False
    cleaned = host.rstrip(".").lower()
    return any(cleaned == suffix or cleaned.endswith("." + suffix) for suffix in _PROVIDER_MEDIA_HOSTS)


def safe_media_url(value: Any) -> str | None:
    """Conservative HTTPS media URL validation without downloading or DNS resolution."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
        or "\\" in value
    ):
        return None
    try:
        parsed = urlsplit(value)
        host = parsed.hostname.rstrip(".") if parsed.hostname else None
        if (
            parsed.scheme != "https"
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or (parsed.query and not _is_provider_media_host(host))
            or parsed.fragment
            or parsed.port not in (None, 443)
        ):
            return None
        if not _is_public_host(host):
            return None
    except ValueError:
        return None
    return value


def attachment_evidence(att: Any) -> dict[str, Any]:
    """Project one staged attachment to display evidence.

    `url` is a direct media file; `poster`/`page` are display-only references.
    A page never becomes `url`, so it can never be requested as media.
    """
    if not isinstance(att, dict):
        return {
            "type": "unknown",
            "url": None,
            "status": "unsupported_attachment",
            "label": _MEDIA_LABELS["unknown"],
            "fallback_label": "Неподдерживаемое вложение",
        }
    raw_type = att.get("type")
    media_type = _MEDIA_TYPES.get(raw_type.lower(), "unknown") if isinstance(raw_type, str) else "unknown"
    url = safe_media_url(att.get("url")) if media_type != "unknown" else None
    poster = safe_media_url(att.get("poster")) if media_type == "video" else None
    page = safe_media_url(att.get("page")) if media_type in ("video", "audio") else None
    if url:
        entry: dict[str, Any] = {
            "type": media_type,
            "url": url,
            "status": "available",
            "label": _MEDIA_LABELS[media_type],
            "fallback_label": None,
        }
    elif page:
        # The page is a usable link but not a media body, so it is neither
        # "available" media nor a missing reference.
        entry = {
            "type": media_type,
            "url": None,
            "status": "page_reference",
            "label": _MEDIA_LABELS[media_type],
            "fallback_label": None,
        }
    else:
        status = "unsupported_attachment" if media_type == "unknown" else "missing_media_url"
        fallback = (
            "Неподдерживаемое вложение"
            if status == "unsupported_attachment"
            else {
                "image": "Изображение без прямой ссылки",
                "video": "Видео без прямой ссылки",
                "audio": "Аудио без прямой ссылки",
            }.get(media_type, "Медиа без прямой ссылки")
        )
        entry = {
            "type": media_type,
            "url": None,
            "status": status,
            "label": _MEDIA_LABELS[media_type],
            "fallback_label": fallback,
        }
    if poster:
        entry["poster"] = poster
    if page:
        entry["page"] = page
    return entry


def extract_post_evidence(summary_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Project per-post permalink and media URL references with explicit fallback states."""
    data = _as_dict(summary_data)
    stats = _as_dict(data.get("content_statistics"))
    source_meta = _as_dict(data.get("source_metadata"))
    raw_items = _as_list(stats.get("post_evidence")) + _as_list(data.get("post_evidence"))
    out: list[dict[str, Any]] = []
    seen_keys: set[tuple[str | None, str | None]] = set()

    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        permalink = safe_original_url(raw.get("permalink") or raw.get("url"))
        parent_permalink = safe_original_url(raw.get("parent_permalink"))
        raw_ext_id = raw.get("external_id")
        ext_id = (
            str(raw_ext_id).strip()[:128]
            if isinstance(raw_ext_id, (str, int)) and not isinstance(raw_ext_id, bool) and str(raw_ext_id).strip()
            else None
        )
        attachments: list[dict[str, str | None]] = []
        media_urls: list[str] = []
        seen_media_urls: set[str] = set()

        raw_attachments = _as_list(raw.get("attachments"))
        if not raw_attachments and _as_list(raw.get("media_urls")):
            raw_attachments = [{"type": "image", "url": u} for u in _as_list(raw.get("media_urls"))]

        for att in raw_attachments:
            entry = attachment_evidence(att)
            url = entry.get("url")
            if url:
                if url in seen_media_urls:
                    continue
                seen_media_urls.add(url)
                # Only a direct image/video file is analyzable media. Audio is
                # evidence and displayed, but never sent to a media stage.
                if entry["type"] in ("image", "video"):
                    media_urls.append(url)
            attachments.append(entry)

        if not permalink and not parent_permalink and not attachments and not ext_id:
            continue

        dedup_key = (ext_id, permalink)
        if dedup_key != (None, None) and dedup_key in seen_keys:
            continue
        if dedup_key != (None, None):
            seen_keys.add(dedup_key)

        content_type = "comment" if str(raw.get("content_type") or "").lower() == "comment" else "post"
        published_at = raw.get("published_at") if isinstance(raw.get("published_at"), str) else None
        raw_author = raw.get("author_name")
        author_name = " ".join(raw_author.split())[:120] if isinstance(raw_author, str) and raw_author.strip() else None
        raw_metrics = raw.get("metrics")
        metrics: dict[str, int] = {}
        if isinstance(raw_metrics, dict):
            for mkey in ("reactions", "likes", "comments", "shares", "views"):
                mval = metric_number(raw_metrics.get(mkey))
                if mval is not None:
                    metrics[mkey] = int(mval)
        source_id = (
            raw.get("source_id")
            if type(raw.get("source_id")) is int
            else (source_meta.get("source_id") if type(source_meta.get("source_id")) is int else None)
        )
        tenant_id = (
            raw.get("tenant_id")
            if type(raw.get("tenant_id")) is int
            else (source_meta.get("tenant_id") if type(source_meta.get("tenant_id")) is int else None)
        )
        entry: dict[str, Any] = {
            "external_id": ext_id,
            "content_type": content_type,
            "permalink": permalink,
            "media_urls": media_urls,
            "attachments": attachments,
        }
        if parent_permalink:
            entry["parent_permalink"] = parent_permalink
        if published_at:
            entry["published_at"] = published_at
        if author_name:
            entry["author_name"] = author_name
        if metrics:
            entry["metrics"] = metrics
        if source_id is not None:
            entry["source_id"] = source_id
        if tenant_id is not None:
            entry["tenant_id"] = tenant_id
        if isinstance(raw.get("content_hash"), str) and raw["content_hash"]:
            entry["content_hash"] = raw["content_hash"]
        out.append(entry)
        if len(out) >= 50:
            break

    return out


def merge_parsed_analysis(value: Any) -> dict[str, Any]:
    """Overlay a stored container's parsed dict without mutating either input.

    Parsed fields win even when None/empty; merge only one level, not recursively.
    Malformed containers/parsed fields retain the existing conservative fallback.
    """
    container = _as_dict(value)
    return {**container, **_as_dict(container.get("parsed"))}


def first_analysis_value(containers: Iterable[Any], keys: tuple[str, ...]) -> Any:
    """Read containers in caller order, then field aliases in caller order.

    Ignore only None, empty string and empty list. Zero, False and empty dict
    remain stored values. Do not merge parsed data, coerce values or choose a
    universal precedence: rendering and aggregation deliberately differ.
    """
    for container in containers:
        if not isinstance(container, dict):
            continue
        for key in keys:
            value = container.get(key)
            if value is not None and value != "" and value != []:
                return value
    return None


def extract_text_analysis(summary_data: dict[str, Any]) -> dict[str, Any]:
    multi = _as_dict(summary_data.get("multi_llm_analysis"))
    return merge_parsed_analysis(multi.get("text_analysis"))


def extract_content_statistics(summary_data: dict[str, Any]) -> dict[str, Any]:
    stats = _as_dict(summary_data.get("content_statistics"))
    coverage = _as_dict(stats.get("metric_coverage"))
    keys = (
        "total_posts",
        "total_reactions",
        "total_comments",
        "total_views",
        "active_users",
        "messages_count",
        "engagement_rate",
    )
    out = {}
    for key in keys:
        value = metric_number(stats.get(key))
        info = _as_dict(coverage.get(key))
        if info:
            if (
                type(info.get("known")) is not int
                or type(info.get("total")) is not int
                or info["total"] <= 0
                or info["known"] != info["total"]
            ):
                value = None
        elif value == 0:
            value = None
        out[key] = value
    for name, total_key in (
        ("avg_reactions_per_post", "total_reactions"),
        ("avg_comments_per_post", "total_comments"),
        ("avg_views_per_post", "total_views"),
    ):
        posts, total = out["total_posts"], out[total_key]
        out[name] = total / posts if posts is not None and posts > 0 and total is not None else None
    if _as_dict(summary_data.get("period_rollup")):
        out["active_users"] = None  # Summed daily authors are not unique period authors.
    return out


def _label_for_score(score: float) -> str:
    return "Позитивный" if score > 0.6 else "Негативный" if score < 0.4 else "Нейтральный"


def sentiment_summary(summary_data: dict[str, Any]) -> dict[str, Any]:
    text = extract_text_analysis(summary_data)
    unified = merge_parsed_analysis(summary_data.get("unified_summary"))
    score = None
    for container in (text, unified, summary_data):
        candidate = metric_number(container.get("sentiment_score"))
        if candidate is not None and candidate <= 1:
            score = candidate
            break
    return {"score": score, "label": _label_for_score(score) if score is not None else "—"}


def summary_display_heading(summary: Any, limit: int = 120) -> str | None:
    """A short stored-summary excerpt, not an invented title or execution status."""
    if not isinstance(summary, str):
        return None
    value = " ".join(summary.split())
    if not value:
        return None
    # Conservative sentence boundaries: keep decimals and common abbreviations
    # (e.g. ул. Ленина, г. Киров, т. д.) intact rather than cutting at every dot.
    abbreviations = {
        "г",
        "ул",
        "д",
        "им",
        "др",
        "т",
        "п",
        "рис",
        "стр",
        "см",
        "руб",
        "млн",
        "млрд",
        "mr",
        "mrs",
        "ms",
        "dr",
        "vs",
        "т.д",
        "т.п",
        "т.е",
        "e.g",
        "i.e",
    }
    for match in re.finditer(r"[.!?…]+(?=\s|$)", value):
        prefix = value[: match.start()]
        token = re.search(r"([^\s]+)$", prefix)
        word = token.group(1) if token else ""
        if match.group() == "." and (
            word.casefold().rstrip(".") in abbreviations or (len(word) == 1 and word.isupper())
        ):
            continue
        value = value[: match.end()]
        break
    if len(value) <= limit:
        return value
    shortened = value[: limit - 1].rstrip()
    boundary = shortened.rfind(" ")
    if boundary >= limit // 2:
        shortened = shortened[:boundary]
    return shortened.rstrip(" .,;:!?…") + "…"


# Codes written by the analyzer next to `analysis_complete = False`.
COVERAGE_LIMIT_LABELS = {
    "text_sampled": "часть текстов не вошла в выборку для анализа",
    "media_uncovered": "часть вложений (изображения, видео, файлы) не проанализирована",
    "audio_unanalysed": "аудио во вложениях показано, но не проанализировано",
    "stage_failed": "один из этапов анализа завершился ошибкой",
}


def analysis_coverage(summary_data: Any) -> dict[str, Any]:
    """Explicit incomplete-coverage marker for display.

    Only a stored `analysis_complete is False` counts as incomplete. A missing
    marker is unknown coverage, never proof of a complete analysis, so callers
    must not render it as "complete". Unknown reason codes are ignored.
    """
    meta = _as_dict(_as_dict(summary_data).get("analysis_metadata"))
    incomplete = meta.get("analysis_complete") is False
    reasons: list[str] = []
    if incomplete:
        for code in _as_list(meta.get("coverage_limits")):
            label = COVERAGE_LIMIT_LABELS.get(code) if isinstance(code, str) else None
            if label and label not in reasons:
                reasons.append(label)
    result: dict[str, Any] = {"incomplete": incomplete, "reasons": reasons}
    if meta.get("media_sampled") is True:
        analyzed = meta.get("media_urls_analyzed")
        total = meta.get("media_urls_total")
        result["media_sampled"] = True
        if type(analyzed) is int and analyzed >= 0 and type(total) is int and total >= analyzed:
            result["media_urls_analyzed"] = analyzed
            result["media_urls_total"] = total
            result["sampling_note"] = f"проанализирована выборка {analyzed} из {total} вложений по лимиту"
        else:
            result["sampling_note"] = "часть вложений пропущена по лимиту выборки"
    return result


def render_analysis(summary_data: dict[str, Any], *, source_name: str | None = None) -> dict[str, Any]:
    data = _as_dict(summary_data)
    text = extract_text_analysis(data)
    unified = merge_parsed_analysis(data.get("unified_summary"))
    legacy = merge_parsed_analysis(data.get("ai_analysis"))
    containers = (data, text, unified, legacy)

    def first(*keys):
        return first_analysis_value(containers, keys)

    raw_topics = _as_list(first("main_topics", "topics", "key_topics"))
    topics = []
    for topic in raw_topics:
        value = (
            topic
            if isinstance(topic, str)
            else (_as_dict(topic).get("topic") or _as_dict(topic).get("name") or _as_dict(topic).get("key"))
        )
        if isinstance(value, str) and value.strip() and value.strip() not in topics:
            topics.append(value.strip())
    title = next(
        (
            c["analysis_title"].strip()
            for c in containers
            if isinstance(c.get("analysis_title"), str) and c["analysis_title"].strip()
        ),
        None,
    )
    summary = next(
        (
            c[key].strip()
            for c in containers
            for key in ("analysis_summary", "summary")
            if isinstance(c.get(key), str) and c[key].strip()
        ),
        None,
    )
    # One stored-data cascade shared by every web analysis entry point.
    display_title = title or summary_display_heading(summary) or (topics[0] if topics else None)
    title = title or (topics[0] if topics else None)
    stats = _as_dict(data.get("content_statistics"))
    source_meta = _as_dict(data.get("source_metadata"))
    name = source_name or source_meta.get("source_name")
    display_title = display_title or (
        f"Материалы источника «{name.strip()}»" if isinstance(name, str) and name.strip() else "Материалы источника"
    )
    post_evidence = extract_post_evidence(data)
    originals = []
    candidates = _as_list(stats.get("original_links")) + _as_list(data.get("original_links"))
    for key in ("original_url", "post_url", "permalink"):
        candidates += [data.get(key), source_meta.get(key)]
    for item in post_evidence:
        if item.get("permalink"):
            candidates.append(item["permalink"])
    for candidate in candidates:
        url = safe_original_url(candidate.get("url") if isinstance(candidate, dict) else candidate)
        if url and url not in originals:
            originals.append(url)
    window = _as_dict(stats.get("content_date_range"))
    date_range = _as_dict(stats.get("date_range"))
    rollup = _as_dict(data.get("period_rollup"))
    return {
        "analysis_title": title,
        "display_title": display_title,
        "analysis_summary": summary,
        "main_topics": topics,
        "overall_mood": first("overall_mood"),
        "highlights": _as_list(first("highlights")),
        "highlights_available": any(isinstance(c.get("highlights"), list) for c in containers),
        "sentiment": sentiment_summary(data),
        "toxicity_score": first("toxicity_score"),
        "toxicity_category": first("toxicity_category"),
        "content_statistics": extract_content_statistics(data),
        "metric_coverage": _as_dict(stats.get("metric_coverage")),
        "metrics_legacy": not bool(stats.get("metric_coverage")),
        "source_metadata": source_meta,
        "scenario_metadata": _as_dict(data.get("scenario_metadata")),
        "analysis_metadata": _as_dict(data.get("analysis_metadata")),
        "coverage": analysis_coverage(data),
        "unified_summary": unified,
        "original_links": originals[:50],
        "post_evidence": post_evidence,
        "content_window_start": window.get("earliest") or rollup.get("start") or date_range.get("first"),
        "content_window_end": window.get("latest") or rollup.get("end") or date_range.get("last"),
    }


def split_post_title_and_body(
    raw_text: Any, existing_title: str | None = None, *, title_limit: int = 160
) -> tuple[str | None, str | None]:
    """Derive display-only title (first non-empty line) and body remainder."""
    title = existing_title.strip() if isinstance(existing_title, str) and existing_title.strip() else None
    if not isinstance(raw_text, str) or not raw_text.strip():
        return title, None
    body = raw_text.strip()
    if not title:
        first_line = next((line.strip() for line in raw_text.splitlines() if line.strip()), "")
        if first_line:
            title = first_line[:title_limit] + ("…" if len(first_line) > title_limit else "")
    if title:
        prefix = title.rstrip("…")
        if prefix and body.startswith(prefix):
            body = body[len(prefix) :].lstrip(" \n\t")
    return title, (body or None)


def _normalize_post_metrics(raw_metrics: Any) -> dict[str, int]:
    metrics: dict[str, int] = {}
    if not isinstance(raw_metrics, dict):
        return metrics
    for field in ("reactions", "likes", "comments", "shares", "views"):
        val = metric_number(raw_metrics.get(field))
        if val is not None:
            metrics[field] = int(val)
    return metrics


def _normalize_post_attachments(raw_attachments: Any) -> tuple[list[dict[str, Any]], list[str]]:
    entries: list[dict[str, Any]] = []
    urls: list[str] = []
    seen_urls: set[str] = set()
    for att in _as_list(raw_attachments):
        entry = attachment_evidence(att)
        url = entry.get("url")
        if url:
            if url in seen_urls:
                continue
            seen_urls.add(url)
            if entry["type"] in ("image", "video"):
                urls.append(url)
        entries.append(entry)
    return entries, urls


def collected_item_to_evidence(
    item: Any,
    *,
    source_name: str | None = None,
    platform: str | None = None,
) -> dict[str, Any]:
    """Project a CollectedItem row into the post-evidence display contract."""
    from datetime import datetime

    from app.utils.date_parsing import universal_date_parser

    raw_ext_id = getattr(item, "external_id", None)
    ext_id = (
        str(raw_ext_id).strip()[:128]
        if isinstance(raw_ext_id, (str, int)) and not isinstance(raw_ext_id, bool) and str(raw_ext_id).strip()
        else None
    )
    author = getattr(item, "author", None)
    author_name: str | None = None
    if isinstance(author, dict):
        raw_name = author.get("name") or author.get("username")
        if isinstance(raw_name, str) and raw_name.strip():
            author_name = " ".join(raw_name.split())[:120]

    raw_published = getattr(item, "published_at", None)
    if isinstance(raw_published, datetime):
        published_at: str | None = raw_published.isoformat()
        published_dt = universal_date_parser(raw_published)
    elif isinstance(raw_published, str) and raw_published.strip():
        published_at = raw_published.strip()
        published_dt = universal_date_parser(published_at)
    else:
        published_at = None
        published_dt = None

    raw_metrics = getattr(item, "metrics", None)
    metrics = _normalize_post_metrics(raw_metrics)
    parent_permalink = None
    if isinstance(raw_metrics, dict) and isinstance(raw_metrics.get("parent_context"), dict):
        parent_permalink = safe_original_url(raw_metrics["parent_context"].get("permalink"))
    if not parent_permalink:
        parent_permalink = safe_original_url(getattr(item, "parent_permalink", None))

    attachments, media_urls = _normalize_post_attachments(getattr(item, "attachments", None))
    title, text = split_post_title_and_body(getattr(item, "text", None))
    content_type = "comment" if str(getattr(item, "content_type", "") or "").lower() == "comment" else "post"

    entry: dict[str, Any] = {
        "id": getattr(item, "id", None),
        "external_id": ext_id,
        "content_type": content_type,
        "permalink": safe_original_url(getattr(item, "permalink", None)),
        "media_urls": media_urls,
        "attachments": attachments,
    }
    if parent_permalink:
        entry["parent_permalink"] = parent_permalink
    if published_at:
        entry["published_at"] = published_at
    if published_dt is not None:
        entry["published_dt"] = published_dt
    if author_name:
        entry["author_name"] = author_name
    if metrics:
        entry["metrics"] = metrics
    if title:
        entry["title"] = title
    if text:
        entry["text"] = text
    source_id = getattr(item, "source_id", None)
    if type(source_id) is int:
        entry["source_id"] = source_id
    if source_name:
        entry["source_name"] = source_name
    item_platform = platform or getattr(item, "platform", None)
    if isinstance(item_platform, str) and item_platform.strip():
        entry["platform"] = item_platform.strip()
    content_hash = getattr(item, "content_hash", None)
    if isinstance(content_hash, str) and content_hash:
        entry["content_hash"] = content_hash
    return entry


def backfill_evidence_from_collected(evidence: list[dict[str, Any]], rows: Iterable[Any]) -> None:
    """Enrich stored post_evidence dicts with media, author, dates, metrics, and text from CollectedItem rows."""
    by_key: dict[tuple[int | None, str], Any] = {}
    by_hash: dict[str, Any] = {}
    by_ext: dict[tuple[int | None, str], Any] = {}
    for item in rows:
        sid = getattr(item, "source_id", None)
        chash = getattr(item, "content_hash", None)
        ext = getattr(item, "external_id", None)
        if isinstance(chash, str) and chash:
            by_key.setdefault((sid, chash), item)
            by_hash.setdefault(chash, item)
        if isinstance(ext, (str, int)) and not isinstance(ext, bool) and str(ext).strip():
            by_ext.setdefault((sid, str(ext).strip()[:128]), item)

    for ev in evidence:
        if not isinstance(ev, dict):
            continue
        source_id = ev.get("source_id")
        chash = ev.get("content_hash")
        ext_id = ev.get("external_id")
        item = None
        if isinstance(chash, str) and chash:
            if type(source_id) is int:
                item = by_key.get((source_id, chash))
            else:
                item = by_hash.get(chash)
        if item is None and isinstance(ext_id, str) and ext_id and type(source_id) is int:
            item = by_ext.get((source_id, ext_id))
        if item is None:
            continue

        if not ev.get("media_urls"):
            entries, urls = _normalize_post_attachments(getattr(item, "attachments", None))
            if entries:
                ev["media_urls"] = urls
                ev["attachments"] = entries
        if not ev.get("author_name"):
            author = getattr(item, "author", None)
            if isinstance(author, dict):
                name = author.get("name") or author.get("username")
                if isinstance(name, str) and name.strip():
                    ev["author_name"] = " ".join(name.split())[:120]
        if not ev.get("published_at") and getattr(item, "published_at", None) is not None:
            raw_pub = item.published_at
            ev["published_at"] = raw_pub.isoformat() if hasattr(raw_pub, "isoformat") else str(raw_pub)
        if not ev.get("metrics"):
            metrics = _normalize_post_metrics(getattr(item, "metrics", None))
            if metrics:
                ev["metrics"] = metrics
        if not ev.get("title") or not ev.get("text"):
            title, body = split_post_title_and_body(getattr(item, "text", None), ev.get("title"))
            if not ev.get("title") and title:
                ev["title"] = title
            if not ev.get("text") and body:
                ev["text"] = body
