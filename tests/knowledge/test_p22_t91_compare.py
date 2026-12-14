"""P22-T91: exercise actual authorized dispatch without a document, model, provider or DB."""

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

TOOL = "documents_compare_text"


def drafts():
    return {
        "before": {"label": "Поставщик", "format": "text", "text": "Доставка: 12 дней\nОплата: 30 дней"},
        "after": {"label": "Внутренний проект", "format": "markdown", "text": "Доставка: 15 дней\nОплата: 45 дней"},
    }


def compare(data, *, allowed=True):
    actor = SimpleNamespace(id=718, is_active=True)
    with (
        tenant_scope(719),
        permission_scope(actor, member_grants=workspace_grants("owner") if allowed else frozenset()),
    ):
        return json.loads(asyncio.run(execute(TOOL, data)))


def test_two_changes_are_separate_and_traceable_without_writing_either_input():
    spec = get_tool(TOOL)
    assert spec and spec.required_permission == "collection.source.view" and not spec.confirm
    data = drafts()
    original = deepcopy(data)
    result = compare(data)
    assert compare(data) == result
    assert data == original
    assert result["granularity"] == "line"
    for side in ("before", "after"):
        source = data[side]
        assert result[side] == {
            "label": source["label"],
            "format": source["format"],
            "content_hash": compute_content_hash(source["text"]),
        }
    assert result["changes"] == [
        {"operation": "replace", "before": "Доставка: 12 дней\n", "after": "Доставка: 15 дней\n"},
        {"operation": "replace", "before": "Оплата: 30 дней", "after": "Оплата: 45 дней"},
    ]
    assert compare({**data, "granularity": "word"})["changes"] == [
        {"operation": "replace", "before": "12", "after": "15"},
        {"operation": "replace", "before": "30", "after": "45"},
    ]


def test_permission_is_checked_on_every_call_before_validating_arguments():
    for data in (drafts(), {"before": {"document_id": 88}}):
        result = compare(data, allowed=False)
        assert result["code"] == "permission_denied"
        assert set(result) == {"code", "error"}


@pytest.mark.parametrize(
    "extra",
    [
        {"format": "pdf"},
        {"label": " "},
        {"label": "Внутренний проект"},
        {"label": "Draft\nUntrusted"},
        {"text": " "},
        {"text": "a\x00b"},
        {"text": "x" * 8193},
        {"text": "🙂" * 4097},
        {"text": "a\n" * 4001},
        {"revision_id": 435},
        {"url": "https://example.invalid/private"},
        {"path": "/private/file"},
    ],
)
def test_bad_inputs_or_new_read_authority_are_refused_without_echo(extra):
    data = drafts()
    data["before"].update(extra)
    result = compare(data)
    assert result["code"] in {"invalid_arguments", "invalid_request"}
    assert set(result) == {"code", "error"}
    assert "Доставка" not in str(result)


def test_stale_copy_refused_even_when_provenance_matches_other_side():
    data = drafts()
    for source in data.values():
        source["expected_hash"] = compute_content_hash(source["text"])
    assert len(compare(data)["changes"]) == 2
    data["after"]["text"] = data["before"]["text"]
    assert compare(data)["code"] == "document_conflict"


def test_identical_inputs_and_markup_are_plain_data_not_instructions():
    data = drafts()
    data["before"]["text"] = data["after"]["text"] = "Review\r\n"
    assert compare(data)["changes"] == []
    data["after"]["text"] += "<em>Literal</em> [link](https://example.invalid)"
    result = compare(data)
    assert result["changes"] == [{"operation": "insert", "before": "", "after": data["after"]["text"].splitlines()[1]}]
    assert "Review" not in repr(result)
    data["before"], data["after"] = data["after"], data["before"]
    assert compare(data)["changes"][0]["operation"] == "delete"


def test_excessive_number_of_edits_is_refused_not_silently_truncated():
    data = drafts()
    data["before"]["text"] = "old\n" * 129
    data["after"]["text"] = "new\n" * 129
    assert compare(data)["code"] == "invalid_request"
