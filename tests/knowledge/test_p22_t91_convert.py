"""P22-T91: real scoped dispatch and CommonMark parser; no model, files, HTTP or DB."""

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

TOOL = "documents_convert_text"


def args(text="**Доставка:** 5 дней"):
    return {"source": {"label": "Условия", "format": "markdown", "text": text}, "target_format": "text"}


def convert(data, *, allowed=True):
    actor = SimpleNamespace(id=718, is_active=True)
    with (
        tenant_scope(719),
        permission_scope(actor, member_grants=workspace_grants("owner") if allowed else frozenset()),
    ):
        return json.loads(asyncio.run(execute(TOOL, data)))


def test_markdown_to_plain_text_is_labeled_traceable_and_never_applied():
    spec = get_tool(TOOL)
    assert spec and spec.required_permission == "collection.source.view" and not spec.confirm
    text = (
        "# **Условия**\r\n\r\n"
        "См. [*прайс*][doc] &amp; ![**Схема** и `код`](https://example.invalid/map).\n\n"
        '[doc]: https://example.invalid/private "Внутренний адрес"'
    )
    data = args(text)
    digest = compute_content_hash(text)
    data["source"]["expected_hash"] = digest
    original = deepcopy(data)
    result = convert(data)
    assert result == convert(data)
    assert data == original
    assert result["source"] == {"label": "Условия", "format": "markdown", "content_hash": digest}
    assert result["status"] == "converted_draft" and not result["applied"]
    draft = result["draft"]
    assert "Черновик" in draft["label"] and draft["format"] == "text"
    assert draft["text"] == "Условия\n\nСм. прайс & Схема и код."
    assert draft["content_hash"] == compute_content_hash(draft["text"])
    assert "example.invalid" not in str(result) and "Внутренний адрес" not in str(result)
    assert "ссыл" in result["warning"] and "форматир" in result["warning"]


def test_nested_blocks_breaks_and_code_are_plain_data_not_html_or_instructions():
    text = (
        "> 1. **Один**\n> 2. Два  \n>    и три\n\n"
        "Строка\nещё строка\n\n~~~py\n  print('**без изменений**')\n~~~\n\n"
        "Литерал: `<b>code</b>`"
    )
    assert convert(args(text))["draft"]["text"] == (
        "Один\n\nДва\nи три\n\nСтрока\nещё строка\n\n  print('**без изменений**')\n\nЛитерал: <b>code</b>"
    )


def test_permission_precedes_validation_even_for_bad_inputs():
    for data in (args(), {"source": {"document_id": 91}}):
        assert convert(data, allowed=False) == {"code": "permission_denied", "error": "Permission denied"}


def test_stale_refusal_does_not_echo_or_return_a_derivative():
    data = args()
    data["source"]["expected_hash"] = compute_content_hash("stale")
    refusal = convert(data)
    assert refusal["code"] == "document_conflict" and set(refusal) == {"error", "code"}
    assert "Доставка" not in str(refusal)


@pytest.mark.parametrize(
    "extra",
    [
        {"format": "text"},
        {"format": "docx"},
        {"format": "Markdown"},
        {"url": "https://example.invalid"},
        {"document_id": 7},
        {"revision_id": 11},
        {"path": "/private/file"},
        {"expected_hash": "none"},
        {"label": "\n"},
        {"text": " "},
        {"text": "a\x00b"},
        {"text": "x" * 8193},
        {"text": "🙂" * 4097},
    ],
)
def test_ineligible_input_never_grants_a_lookup(extra):
    data = args()
    data["source"].update(extra)
    refusal = convert(data)
    assert refusal["code"] in {"invalid_request", "invalid_arguments"}
    assert set(refusal) == {"error", "code"}


@pytest.mark.parametrize("extra", [{"target_format": "pdf"}, {"target_format": "markdown"}, {"save": True}])
def test_no_other_format_or_storage_authority(extra):
    refusal = convert({**args(), **extra})
    assert refusal["code"] == "invalid_arguments"


@pytest.mark.parametrize(
    "source",
    [
        "Нельзя <i>публиковать</i>",
        "<div>Скрыто</div>",
        "![<b>Скрыто</b>](https://example.invalid)",
        "Безопасно\n\n<!-- скрытый блок -->",
        "---",
        "[doc]: https://example.invalid",
        "![](https://example.invalid)",
        "Оставить\n\n" + "> " * 24 + "хвост",
        "![" * 24 + "alt" + "](x)" * 24,
    ],
)
def test_html_empty_or_excessive_nesting_fails_without_partial_result(source):
    result = convert(args(source))
    assert result["code"] == "invalid_request" and set(result) == {"error", "code"}
    assert "Скрыто" not in str(result) and "example.invalid" not in str(result)


def test_accepted_unicode_limit_remains_exact():
    text = "🙂" * 4096
    assert convert(args(text))["draft"]["text"] == text


@pytest.mark.parametrize("prefix", ["x" * 8187, "🙂" * 4094 + "xyz"])
def test_expansion_over_the_character_or_byte_limit_fails_without_truncation(prefix):
    # An empty heading between paragraphs becomes two paragraph separators.
    assert convert(args("a\n#\nx"))["draft"]["text"] == "a\n\n\n\nx"
    result = convert(args(prefix + "a\n#\nx"))
    assert result["code"] == "invalid_request" and set(result) == {"error", "code"}


def test_nested_alternative_and_code_text_are_kept_without_destinations():
    result = convert(args("![Карта ![*парк*](inner.png) и `река`](outer.png)"))
    assert result["draft"]["text"] == "Карта парк и река"
    assert ".png" not in str(result)
