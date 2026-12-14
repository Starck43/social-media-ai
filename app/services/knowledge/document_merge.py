"""Read-only ordered joins of literal inline copies; no stored document lookups."""

from typing import Annotated

from pydantic import Field, TypeAdapter

from app.services.knowledge.document_contracts import ComparisonDraft
from app.services.knowledge.documents import DocumentConflict, compute_content_hash

_SOURCES = TypeAdapter(Annotated[list[ComparisonDraft], Field(min_length=2, max_length=8)])


def merge_document_text(sources: list[dict]) -> dict:
    """Record half-open Unicode character spans, excluding the inserted separators."""
    copies = _SOURCES.validate_python(sources, strict=True)
    if len({part.label.casefold() for part in copies}) != len(copies):
        raise ValueError("indistinguishable_draft_labels")
    if len({part.format for part in copies}) != 1:
        raise ValueError("mixed_draft_formats")

    separator = "\n\n"
    provenance = []
    start = 0
    for part in copies:
        digest = compute_content_hash(part.text)
        if part.expected_hash is not None and part.expected_hash != digest:
            raise DocumentConflict("draft_changed")
        end = start + len(part.text)
        provenance.append(
            {"label": part.label, "format": part.format, "content_hash": digest, "start": start, "end": end}
        )
        start = end + len(separator)

    # Apply the same text and byte limits to the whole result, including separators.
    draft = ComparisonDraft(
        label="Черновик: объединённый текст", format=copies[0].format, text=separator.join(part.text for part in copies)
    )
    return {
        "status": "merged_draft",
        "applied": False,
        "sources": provenance,
        "draft": {**draft.model_dump(exclude_none=True), "content_hash": compute_content_hash(draft.text)},
        "warning": (
            "Проверьте границы разделов: разметка Markdown может продолжаться в следующем фрагменте."
            if draft.format == "markdown"
            else None
        ),
    }
