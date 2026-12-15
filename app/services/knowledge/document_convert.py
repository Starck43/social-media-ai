"""One lossy conversion: explicitly supplied CommonMark source to plain text."""

from markdown_it import MarkdownIt
from markdown_it.token import Token

from app.services.knowledge.document_contracts import ComparisonDraft
from app.services.knowledge.documents import DocumentConflict, compute_content_hash

_MAX_DEPTH = 16


def _inline(tokens: list[Token], depth: int = 0) -> str:
    parts = []
    for token in tokens:
        if depth + token.level > _MAX_DEPTH:
            raise ValueError("markdown_too_deep")
        if token.type in ("text", "code_inline"):
            parts.append(token.content)
        elif token.type in ("softbreak", "hardbreak"):
            parts.append("\n")
        elif token.type == "image":
            # Only the alt tokens. No destination, title, rendering or fetch.
            parts.append(_inline(token.children or [], depth + token.level + 1))
        elif token.type not in ("link_open", "link_close", "em_open", "em_close", "strong_open", "strong_close"):
            # In particular, raw inline HTML, including inside image alt text.
            raise ValueError("unsupported_markdown")
    return "".join(parts)


def _plain_text(text: str) -> str:
    # Image labels can recursively enter a fresh inline parser. Bound even
    # potential openers before parsing, independently of the block depth.
    if text.count("![") > _MAX_DEPTH:
        raise ValueError("too_many_image_markers")
    # Recognize HTML tokens to reject them. Never call a renderer. Leave
    # headroom below the parser's own cutoff, where it can drop nested blocks.
    parser = MarkdownIt("commonmark", {"html": True, "maxNesting": _MAX_DEPTH + 4})
    blocks = []
    for token in parser.parse(text):
        if token.level > _MAX_DEPTH:
            raise ValueError("markdown_too_deep")
        if token.type == "inline":
            blocks.append(_inline(token.children or []))
        elif token.type in ("fence", "code_block"):
            blocks.append(token.content.removesuffix("\n"))
        elif not token.nesting and token.type != "hr":
            raise ValueError("unsupported_markdown")
    return "\n\n".join(blocks)


def convert_document_text(source: dict, target_format: str) -> dict:
    """Validate input and the complete derivative without truncation or storage."""
    original = ComparisonDraft.model_validate(source, strict=True)
    if original.format != "markdown" or target_format != "text":
        raise ValueError("unsupported_format_pair")
    digest = compute_content_hash(original.text)
    if original.expected_hash is not None and original.expected_hash != digest:
        raise DocumentConflict("draft_changed")
    draft = ComparisonDraft(label="Черновик: обычный текст", format="text", text=_plain_text(original.text))
    return {
        "status": "converted_draft",
        "applied": False,
        "source": {"label": original.label, "format": original.format, "content_hash": digest},
        "draft": {**draft.model_dump(exclude_none=True), "content_hash": compute_content_hash(draft.text)},
        "warning": (
            "Преобразование с потерями: форматирование, структура списков и исходные интервалы не сохраняются. "
            "Вместо ссылок и изображений остаются их подписи, без скрытых адресов и заголовков. "
            "Код остаётся текстом без указания языка."
        ),
    }
