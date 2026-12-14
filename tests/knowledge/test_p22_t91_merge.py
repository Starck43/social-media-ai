"""T91: literal ordered assembly through the permissioned chat registry, without a DB."""

__source_only__ = True

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.agent.tools import execute, get_tool
from app.core.access_catalog import workspace_grants
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.services.knowledge.documents import compute_content_hash

TOOL = "documents_merge_text"


def copies():
    return [
        {"label": "Начало", "format": "text", "text": "  Заказ № 42\r\n"},
        {"label": "Условия", "format": "text", "text": "🚚 Срок: 15 дней."},
        {"label": "Подпись", "format": "text", "text": "Иван\t"},
    ]


def merge(sources, *, allowed=True, **extra):
    actor = SimpleNamespace(id=718, is_active=True)
    with (
        tenant_scope(719),
        permission_scope(actor, member_grants=workspace_grants("owner") if allowed else frozenset()),
    ):
        return json.loads(asyncio.run(execute(TOOL, {"sources": sources, **extra})))


def test_merge_preserves_order_input_and_per_source_provenance():
    spec = get_tool(TOOL)
    assert spec and spec.required_permission == "collection.source.view" and not spec.confirm
    sources = copies()
    for source in sources:
        source["expected_hash"] = compute_content_hash(source["text"])
    original = deepcopy(sources)
    result = merge(sources)
    assert result == merge(sources)
    assert sources == original
    assert result["status"] == "merged_draft" and result["applied"] is False
    text = "  Заказ № 42\r\n\n\n🚚 Срок: 15 дней.\n\nИван\t"
    assert result["draft"]["text"] == text
    assert result["draft"]["format"] == "text"
    assert "Черновик" in result["draft"]["label"]
    assert result["draft"]["content_hash"] == compute_content_hash(text)
    assert len(result["sources"]) == 3
    for part, source in zip(result["sources"], sources, strict=True):
        assert part["label"] == source["label"]
        assert part["format"] == source["format"]
        assert part["content_hash"] == source["expected_hash"]
        assert text[part["start"] : part["end"]] == source["text"]
    reversed_result = merge(sources[::-1])
    assert reversed_result["sources"][0]["label"] == "Подпись"
    assert reversed_result["draft"]["text"] == "Иван\t\n\n🚚 Срок: 15 дней.\n\n  Заказ № 42\r\n"
    assert reversed_result["draft"]["content_hash"] != result["draft"]["content_hash"]


def test_markdown_is_literal_even_with_an_unclosed_fence_and_repeated_content():
    literal = "~~~md\n<img src='https://example.invalid'>\n[link](file:///example)"
    sources = [{"label": f"Копия {i}", "format": "markdown", "text": literal} for i in range(8)]
    result = merge(sources)
    assert result["draft"]["format"] == "markdown"
    assert result["draft"]["text"] == "\n\n".join([literal] * 8)
    assert len(result["sources"]) == 8
    assert result["warning"]


def test_denied_member_gets_no_validation_or_source_echo():
    for sources in (copies(), [{"revision_id": 1}]):
        assert merge(sources, allowed=False) == {"code": "permission_denied", "error": "Permission denied"}


def test_stale_last_copy_aborts_the_entire_merge():
    sources = copies()
    sources[-1]["expected_hash"] = compute_content_hash(sources[0]["text"])
    result = merge(sources)
    assert result["code"] == "document_conflict"
    assert set(result) == {"error", "code"} and "Заказ" not in str(result)


@pytest.mark.parametrize("char,limit", [("x", 8189), ("🙂", 4095)])
def test_separator_and_all_sources_count_toward_the_total_limit(char, limit):
    sources = copies()[:2]
    sources[0]["text"] = char * limit
    sources[1]["text"] = "y" if char == "x" else "yy"
    assert merge(sources)["draft"]["text"] == char * limit + "\n\n" + sources[1]["text"]
    sources[1]["text"] += "y"
    assert merge(sources)["code"] == "invalid_request"


@pytest.mark.parametrize("count", [0, 1, 9])
def test_bad_arity_is_not_silently_repaired(count):
    assert (
        merge([{"label": str(i), "format": "text", "text": "Part"} for i in range(count)])["code"] == "invalid_request"
    )


@pytest.mark.parametrize(
    "change",
    [
        {"format": "markdown"},
        {"format": "pdf"},
        {"text": " "},
        {"text": "abc\x00def"},
        {"text": "x" * 8193},
        {"label": "  начало "},
        {"expected_hash": "broken"},
        {"url": "https://example.invalid"},
        {"revision_id": 1},
        {"path": "/private/file"},
    ],
)
def test_rejects_bad_source_mixed_formats_or_extra_read_authority(change):
    sources = copies()
    sources[-1].update(change)
    result = merge(sources)
    assert result["code"] in {"invalid_request", "invalid_arguments"}
    assert set(result) == {"error", "code"} and "Заказ" not in str(result)


def test_cannot_override_separator_or_request_storage():
    for extra in ({"separator": "replacement"}, {"save": True}, {"document_id": 7}):
        assert merge(copies(), **extra)["code"] == "invalid_arguments"
