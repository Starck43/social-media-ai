"""Present text from the already-authorized results view. No storage or provider calls."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Literal

from app.services.citations import inject_inline_citation_buttons_html, source_refs_from_task_result

from markdown_it import MarkdownIt
from markupsafe import Markup, escape

MAX_CHARS = 32_768
_SECTIONS = {
    "web": ("web_research", "summary"),
    "analysis": ("conclusions", "analysis_summary"),
    "digest": ("digests", "content"),
}
# Markdown-It escapes raw HTML. Images are never fetched, and links must be
# explicit public HTTP(S) URLs under the same policy as the results view.
_PARSER = MarkdownIt("commonmark", {"html": False, "maxNesting": 24}).enable("table").disable("image")


def _safe_link(url):
    from app.services.ai.analysis_render import safe_original_url

    return safe_original_url(url) is not None


_PARSER.validateLink = _safe_link


@dataclass(frozen=True)
class Answer:
    html: Markup
    text: str
    title: str
    document: str
    notes: tuple[str, ...]
    fingerprint: str
    table: tuple[tuple[str, ...], ...]
    formats: tuple[str, ...]
    source_refs: tuple[dict[str, Any], ...] = ()


def _inline(token):
    parts = []
    href = None
    for child in token.children or ():
        if child.type == "link_open":
            href = child.attrGet("href")
        elif child.type == "link_close":
            if href and (not parts or parts[-1] != href):
                parts.append(f" ({href})")
            href = None
        elif child.type in {"text", "code_inline"}:
            parts.append(child.content)
        elif child.type in {"softbreak", "hardbreak"}:
            parts.append("\n")
    return "".join(parts)


def _readable(tokens):
    lines, counters, row = [], [], None
    marker = ""
    for token in tokens:
        if token.type == "ordered_list_open":
            counters.append(int(token.attrGet("start") or 1))
        elif token.type == "bullet_list_open":
            counters.append(None)
        elif token.type in {"ordered_list_close", "bullet_list_close"}:
            counters.pop()
        elif token.type == "list_item_open":
            marker = "• " if counters[-1] is None else f"{counters[-1]}. "
            if counters[-1] is not None:
                counters[-1] += 1
        elif token.type == "tr_open":
            row = []
        elif token.type == "tr_close":
            lines.append(" | ".join(row))
            row = None
        elif token.type == "inline":
            if row is not None:
                row.append(_inline(token))
            else:
                lines.append(marker + _inline(token))
                marker = ""
        elif token.type in {"fence", "code_block"}:
            lines.append(token.content.rstrip("\n"))
    return "\n".join(lines)


def _table(tokens):
    # A workbook is offered for one actual table, not prose split on punctuation.
    if sum(t.type == "table_open" for t in tokens) != 1:
        return ()
    rows = []
    active = False
    for token in tokens:
        if token.type == "table_open":
            active = True
        elif token.type == "table_close":
            break
        elif active and token.type == "tr_open":
            rows.append([])
        elif active and token.type == "inline":
            rows[-1].append(_inline(token))
    if not 2 <= len(rows) <= 1001 or not 1 <= len(rows[0]) <= 32:
        return ()
    if any(len(r) != len(rows[0]) or any(len(c) > 300 for c in r) for r in rows):
        return ()
    return tuple(tuple(r) for r in rows)


def describe(kind, item):
    body = item.get(_SECTIONS[kind][1]) or ""
    title = {"web": "Ответ", "analysis": "Вывод агента", "digest": "Дайджест"}[kind]
    title += f" · запуск #{item.get('run_id')}"
    notes = []
    if kind == "web":
        for link in item.get("citations", ()):
            notes.append(f"[{link['index']}] {link.get('title') or link['url']} · {link['url']}")
        notes.append(f"Прочитано страниц: {item.get('fetched', 0)}. Цитат: {len(item.get('citations', ()))}.")
        if item.get("is_stub"):
            notes.append("Поиск был тестовым.")
        if item.get("text_truncated"):
            notes.append("Длинные страницы прочитаны частично.")
        for key, label in (
            ("provider_output_limit", "Ответ неполный: модель достигла лимита вывода."),
            ("stored_output_limit", "Ответ неполный: сохранена только часть текста."),
            ("unknown_citation", "Есть неподтверждённые ссылки."),
            ("empty_search", "Страницы не найдены."),
            ("partial_search", "Поиск неполный."),
            ("refusals", "Часть страниц недоступна."),
            ("no_pages", "Нет прочитанных страниц."),
            ("no_citations", "Нет проверяемых ссылок на прочитанные страницы."),
        ):
            if key in item.get("uncertainty", ()):
                notes.append(label)
    elif kind == "analysis" and (item.get("coverage") or {}).get("incomplete"):
        reasons = "; ".join(item["coverage"].get("reasons") or ())
        notes.append("Неполный анализ: " + (reasons or "обработана часть материалов."))
    text = "\n\n".join(filter(None, (body, "\n".join(notes))))
    fingerprint = hashlib.sha256(text.encode()).hexdigest()
    source_refs = tuple(source_refs_from_task_result(kind, item))
    if not body or len(text) > MAX_CHARS:
        return Answer(
            Markup("<pre>{}</pre>").format(escape(body)), text, title, text, tuple(notes), fingerprint, (), (), source_refs
        )
    env = {}
    tokens = _PARSER.parse(body, env)
    raw_rendered = _PARSER.renderer.render(tokens, _PARSER.options, env)
    if source_refs:
        raw_rendered = inject_inline_citation_buttons_html(raw_rendered, list(source_refs))
    rendered = Markup(raw_rendered)
    table = _table(tokens)
    formats = ("docx", "pdf")
    if table:
        formats += ("xlsx",)
    document = "\n\n".join(filter(None, (_readable(tokens), "\n".join(notes))))
    return Answer(rendered, text, title, document, tuple(notes), fingerprint, table, formats, source_refs)


def find_answer(payload, kind, run_id, item_id, fingerprint):
    for item in payload.get(_SECTIONS[kind][0], ()):
        if item.get("run_id") != run_id or item.get("id", run_id) != item_id:
            continue
        answer = describe(kind, item)
        if answer.fingerprint == fingerprint and answer.formats:
            return answer
    return None


def export(answer: Answer, fmt: Literal["pdf", "docx", "xlsx"], run_id: int):
    if fmt not in answer.formats:
        raise ValueError("format_unavailable")
    if fmt in ("pdf", "docx"):
        from app.services.knowledge.export import ExportRevision, render_revision

        checksum = hashlib.sha256(answer.document.encode()).hexdigest()
        revision = ExportRevision(run_id, "sha256:" + checksum, answer.title, answer.document)
        result = render_revision(revision, fmt)
        return result.content, result.media_type
    from app.utils.table_export import render_text_workbook

    header, *rows = answer.table
    return (
        render_text_workbook("Таблица", header, tuple(rows), notes=answer.notes),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
