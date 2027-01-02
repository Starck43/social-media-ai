"""Authorization-safe inline source citations and strict grounded mode (P23-T52).

This module is intentionally DB-exempt so web routes, task results, digests,
and unit tests can build, filter, and render inline `[N]` source citations
without leaking cross-workspace, boundary-mismatched, or revoked records.
"""

from __future__ import annotations

import html as html_lib
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

STRICT_GROUNDED_PROMPT_PREFIX = (
    "[Режим ответа: строго по источникам. Опирайся только на подтверждённые факты "
    "из доступных источников и контекста. Ставь inline-ссылки [1], [2] сразу после "
    "каждого факта. Если по части вопроса нет подтверждённых данных в источниках, "
    "прямо напиши «Недостаточно подтверждённых данных в источниках» и не додумывай.]\n"
)

ALLOWED_BOUNDARIES: tuple[str, ...] = ("cloud", "company", "local_only")
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_CITATION_TOKEN_RE = re.compile(r"\[(\d{1,3})\]")
_HTML_SEGMENT_RE = re.compile(
    r"(<(?:code|pre|a)\b[^>]*>.*?</(?:code|pre|a)>|<[^>]+>)",
    re.IGNORECASE | re.DOTALL,
)
_MAX_TITLE_LEN = 180
_MAX_AUTHOR_LEN = 120
_MAX_EXCERPT_LEN = 420
_MAX_URL_LEN = 2048


def parse_strict_grounded_flag(raw: Any) -> bool:
    """Parse strict-grounded composer toggle strictly into a bool."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in _TRUE_VALUES
    return False


def apply_strict_grounded_prefix(
    text: str,
    *,
    strict_grounded: bool,
    is_slash_command: bool = False,
    pending_confirmation: bool = False,
) -> str:
    """Prepend grounded-only instruction when active on a regular user turn."""
    if not strict_grounded or is_slash_command or pending_confirmation:
        return text
    if not text or text.startswith(STRICT_GROUNDED_PROMPT_PREFIX):
        return text
    return f"{STRICT_GROUNDED_PROMPT_PREFIX}{text}"


def strip_strict_grounded_prefix(text: str | None) -> str:
    """Remove internal strict-grounded prefix before displaying transcript text."""
    if not text:
        return ""
    if text.startswith(STRICT_GROUNDED_PROMPT_PREFIX):
        return text[len(STRICT_GROUNDED_PROMPT_PREFIX) :].lstrip()
    return text


def _clean_text(value: Any, *, max_len: int) -> str:
    if value is None:
        return ""
    cleaned = " ".join(str(value).split()).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def _format_timestamp(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            return ""
    return _clean_text(value, max_len=64)


def safe_citation_url(value: Any) -> str | None:
    """Allow only safe internal `/web/...` paths or validated public HTTP(S) URLs."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if (
        not raw
        or len(raw) > _MAX_URL_LEN
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in raw)
        or "\\" in raw
    ):
        return None
    # Internal workspace paths must be rooted cleanly under /web/ without protocol-relative //.
    if raw.startswith("/"):
        if raw.startswith("//") or not raw.startswith("/web/"):
            return None
        parsed = urlsplit(raw)
        if parsed.scheme or parsed.netloc:
            return None
        return raw
    try:
        from app.services.ai.analysis_render import safe_original_url

        return safe_original_url(raw)
    except Exception:
        # Fallback when imported standalone without optional dependencies.
        try:
            parsed = urlsplit(raw)
            if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or parsed.password:
                return None
            host = (parsed.hostname or "").rstrip(".").lower()
            if not host or host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
                return None
            return raw
        except ValueError:
            return None


def _normalize_boundary(raw: Any) -> str:
    candidate = str(raw or "cloud").strip().lower()
    if candidate in ALLOWED_BOUNDARIES:
        return candidate
    return "cloud"


def build_source_refs(
    items: Iterable[dict[str, Any]] | None,
    *,
    tenant_id: int | None = None,
    allowed_boundaries: tuple[str, ...] = ALLOWED_BOUNDARIES,
    include_revoked_placeholders: bool = False,
    max_items: int = 24,
) -> list[dict[str, Any]]:
    """Build ordered, tenant- and boundary-safe `source_refs` payloads.

    Cross-workspace records, out-of-boundary records, and revoked/inaccessible
    records never leak titles, excerpts, or URLs.
    """
    if not items:
        return []

    allowed_set = frozenset(b for b in allowed_boundaries if b in ALLOWED_BOUNDARIES)
    refs: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str, str, str]] = set()

    for raw in items:
        if len(refs) >= max_items:
            break
        if not isinstance(raw, dict):
            continue

        # Never leak evidence belonging to another workspace.
        item_tenant = raw.get("tenant_id")
        if tenant_id is not None and item_tenant is not None and int(item_tenant) != int(tenant_id):
            continue

        boundary = _normalize_boundary(raw.get("boundary") or raw.get("data_boundary"))
        if boundary not in allowed_set:
            continue

        is_revoked = bool(
            raw.get("revoked")
            or raw.get("access_revoked")
            or raw.get("denied")
            or raw.get("accessible") is False
        )
        if is_revoked:
            if not include_revoked_placeholders:
                continue
            source_type = _clean_text(raw.get("source_type") or raw.get("type") or "source", max_len=48) or "source"
            refs.append(
                {
                    "index": len(refs) + 1,
                    "source_type": source_type,
                    "title": "Источник недоступен",
                    "author": "",
                    "timestamp": "",
                    "boundary": boundary,
                    "excerpt": "Доступ к этому источнику отозван или ограничен.",
                    "open_url": None,
                    "revoked": True,
                }
            )
            continue

        source_type = (
            _clean_text(
                raw.get("source_type") or raw.get("platform") or raw.get("type") or raw.get("channel") or "source",
                max_len=48,
            )
            or "source"
        )
        title = _clean_text(
            raw.get("title") or raw.get("source_name") or raw.get("name") or raw.get("ref") or raw.get("source_ref"),
            max_len=_MAX_TITLE_LEN,
        )
        excerpt = _clean_text(
            raw.get("excerpt") or raw.get("snippet") or raw.get("text") or raw.get("summary") or raw.get("content"),
            max_len=_MAX_EXCERPT_LEN,
        )
        open_url = safe_citation_url(
            raw.get("open_url") or raw.get("original_url") or raw.get("url") or raw.get("href")
        )
        if not title and not excerpt and not open_url:
            continue
        if not title:
            title = open_url or f"Источник #{len(refs) + 1}"

        author = _clean_text(raw.get("author") or raw.get("author_name") or raw.get("sender"), max_len=_MAX_AUTHOR_LEN)
        timestamp = _format_timestamp(
            raw.get("timestamp") or raw.get("published_at") or raw.get("created_at") or raw.get("date")
        )
        ref_code = _clean_text(raw.get("ref") or raw.get("source_ref") or raw.get("citation_anchor"), max_len=160)

        dedupe_key = (source_type, title, open_url or "", ref_code, excerpt[:80])
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)

        entry: dict[str, Any] = {
            "index": len(refs) + 1,
            "source_type": source_type,
            "title": title,
            "author": author,
            "timestamp": timestamp,
            "boundary": boundary,
            "excerpt": excerpt,
            "open_url": open_url,
        }
        if ref_code:
            entry["ref"] = ref_code
        refs.append(entry)

    return refs


def source_refs_from_evidence_context(
    selected_context: dict[str, Any] | None,
    *,
    tenant_id: int | None = None,
    allowed_boundaries: tuple[str, ...] = ("cloud",),
) -> list[dict[str, Any]]:
    """Convert an already-authorized chat `selected_context` into `source_refs`."""
    if not isinstance(selected_context, dict):
        return []
    open_url = selected_context.get("open_url") or selected_context.get("href") or selected_context.get("url")
    if not open_url:
        ctx_type = str(selected_context.get("type") or selected_context.get("context_type") or "").strip()
        ctx_id = selected_context.get("id") or selected_context.get("context_id")
        if ctx_type == "document" and ctx_id:
            open_url = f"/web/documents/{ctx_id}"
        elif ctx_type == "contact" and ctx_id:
            open_url = f"/web/contacts/{ctx_id}"
        elif ctx_type == "analytics" and ctx_id:
            open_url = f"/web/analytics/{ctx_id}"
        elif ctx_type == "scenario" and ctx_id:
            open_url = f"/web/scenarios/{ctx_id}"
    candidate = {
        "tenant_id": selected_context.get("tenant_id"),
        "source_type": selected_context.get("source_type")
        or selected_context.get("type")
        or selected_context.get("context_type")
        or "context",
        "title": selected_context.get("title") or selected_context.get("ref") or "Выбранный источник",
        "author": selected_context.get("author") or "",
        "timestamp": selected_context.get("timestamp") or selected_context.get("created_at") or "",
        "boundary": selected_context.get("boundary") or selected_context.get("data_boundary") or "cloud",
        "excerpt": selected_context.get("excerpt") or "",
        "open_url": open_url,
        "ref": selected_context.get("ref") or selected_context.get("source_ref") or "",
        "revoked": selected_context.get("revoked"),
        "accessible": selected_context.get("accessible"),
    }
    return build_source_refs(
        [candidate],
        tenant_id=tenant_id,
        allowed_boundaries=allowed_boundaries,
        include_revoked_placeholders=True,
    )


def source_refs_from_task_result(
    kind: str,
    item: dict[str, Any] | None,
    *,
    tenant_id: int | None = None,
) -> list[dict[str, Any]]:
    """Extract authorized `source_refs` from a web research, analysis, or digest item."""
    if not isinstance(item, dict):
        return []
    if isinstance(item.get("source_refs"), list) and item["source_refs"]:
        return build_source_refs(
            item["source_refs"],
            tenant_id=tenant_id,
            include_revoked_placeholders=True,
        )

    candidates: list[dict[str, Any]] = []
    if kind == "web":
        for link in item.get("citations") or ():
            if not isinstance(link, dict):
                continue
            candidates.append(
                {
                    "tenant_id": link.get("tenant_id"),
                    "source_type": "web",
                    "title": link.get("title") or link.get("url") or "Веб-страница",
                    "author": link.get("author") or link.get("domain") or "",
                    "timestamp": link.get("published_at") or link.get("fetched_at") or "",
                    "boundary": "cloud",
                    "excerpt": link.get("excerpt") or link.get("snippet") or link.get("quote") or "",
                    "open_url": link.get("url"),
                    "revoked": link.get("revoked"),
                    "accessible": link.get("accessible"),
                }
            )
    else:
        for post in item.get("raw_posts") or ():
            if not isinstance(post, dict):
                continue
            candidates.append(
                {
                    "tenant_id": post.get("tenant_id"),
                    "source_type": post.get("source_type")
                    or post.get("platform")
                    or post.get("source_type_label")
                    or "source",
                    "title": post.get("source_name")
                    or post.get("title")
                    or post.get("author_name")
                    or "Публикация",
                    "author": post.get("author_name") or post.get("author") or "",
                    "timestamp": post.get("published_at") or post.get("created_at") or "",
                    "boundary": post.get("boundary") or post.get("data_boundary") or "cloud",
                    "excerpt": post.get("text") or post.get("excerpt") or post.get("content") or "",
                    "open_url": post.get("original_url") or post.get("url"),
                    "ref": post.get("external_id") or "",
                    "revoked": post.get("revoked"),
                    "accessible": post.get("accessible"),
                }
            )

    return build_source_refs(
        candidates,
        tenant_id=tenant_id,
        include_revoked_placeholders=True,
    )


def extract_cited_indices(text: str | None, valid_indices: set[int]) -> list[int]:
    """Return ordered unique `[N]` citation indices that exist in `valid_indices`."""
    if not text or not valid_indices:
        return []
    found: list[int] = []
    seen: set[int] = set()
    for match in _CITATION_TOKEN_RE.finditer(text):
        idx = int(match.group(1))
        if idx in valid_indices and idx not in seen:
            seen.add(idx)
            found.append(idx)
    return found


def inject_inline_citation_buttons_html(rendered_html: str, source_refs: list[dict[str, Any]] | None) -> str:
    """Turn valid `[N]` tokens inside sanitized HTML text nodes into citation pin buttons.

    Skips HTML tags, links, code spans, and preformatted blocks so markup and code
    snippets remain intact. Unmatched `[N]` markers stay plain text.
    """
    if not rendered_html or not source_refs:
        return rendered_html

    by_index = {
        int(ref["index"]): ref
        for ref in source_refs
        if isinstance(ref, dict) and isinstance(ref.get("index"), int)
    }
    if not by_index:
        return rendered_html

    def _replace_text(segment: str) -> str:
        def _sub(match: re.Match[str]) -> str:
            idx = int(match.group(1))
            ref = by_index.get(idx)
            if ref is None:
                return match.group(0)
            title = html_lib.escape(str(ref.get("title") or f"Источник {idx}"), quote=True)
            return (
                f'<button type="button" class="ui-citation-pin" data-citation-pin '
                f'data-citation-index="{idx}" aria-pressed="false" '
                f'aria-label="Источник {idx}: {title}">[{idx}]</button>'
            )

        return _CITATION_TOKEN_RE.sub(_sub, segment)

    parts = _HTML_SEGMENT_RE.split(rendered_html)
    out: list[str] = []
    for idx, part in enumerate(parts):
        if not part:
            continue
        # Odd indices are captured tags / <code> / <pre> / <a> blocks; leave untouched.
        out.append(part if idx % 2 == 1 else _replace_text(part))
    return "".join(out)
