"""Present text from the already-authorized results view. No storage or provider calls."""

from __future__ import annotations

import csv
import hashlib
from dataclasses import dataclass
from importlib.util import find_spec
from io import StringIO
from typing import Literal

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
    fingerprint: str
    table: tuple[tuple[str, ...], ...]
    formats: tuple[str, ...]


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
            rows[-1].append("".join(t.content for t in token.children or () if t.type in {"text", "code_inline"}))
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
            ("unknown_citation", "Есть неподтверждённые ссылки."),
            ("empty_search", "Страницы не найдены."),
            ("partial_search", "Поиск неполный."),
        ):
            if key in item.get("uncertainty", ()):
                notes.append(label)
    text = "\n\n".join(filter(None, (body, "\n".join(notes))))
    fingerprint = hashlib.sha256(text.encode()).hexdigest()
    if not body or len(text) > MAX_CHARS:
        return Answer(Markup("<pre>{}</pre>").format(escape(body)), text, title, fingerprint, (), ())
    env = {}
    tokens = _PARSER.parse(body, env)
    rendered = Markup(_PARSER.renderer.render(tokens, _PARSER.options, env))
    table = _table(tokens)
    formats = ("docx", "pdf")
    if table:
        formats += ("xlsx",) if find_spec("openpyxl") else ("csv",)
    return Answer(rendered, text, title, fingerprint, table, formats)


def find_answer(payload, kind, run_id, item_id, fingerprint):
    for item in payload[_SECTIONS[kind][0]]:
        if item.get("run_id") != run_id or item.get("id", run_id) != item_id:
            continue
        answer = describe(kind, item)
        if answer.fingerprint == fingerprint and answer.formats:
            return answer
    return None


def export(answer: Answer, fmt: Literal["pdf", "docx", "xlsx", "csv"], run_id: int):
    if fmt not in answer.formats:
        raise ValueError("format_unavailable")
    if fmt in ("pdf", "docx"):
        from app.services.knowledge.export import ExportRevision, render_revision

        revision = ExportRevision(run_id, "sha256:" + answer.fingerprint, answer.title, answer.text)
        result = render_revision(revision, fmt)
        return result.content, result.media_type
    header, *rows = answer.table
    if fmt == "xlsx":
        from app.services.onec.export import OneCResultTable, render_xlsx

        table = OneCResultTable("Таблица", header, tuple(rows), "")
        return render_xlsx(table), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    # Excel-compatible CSV when the optional native workbook writer is absent.
    stream = StringIO(newline="")
    writer = csv.writer(stream, delimiter=";", quoting=csv.QUOTE_ALL)
    for row in answer.table:
        writer.writerow(
            [
                "'" + c if c.lstrip().startswith(("=", "+", "-", "@")) or c.startswith(("\t", "\r", "\n")) else c
                for c in row
            ]
        )
    return stream.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8"
