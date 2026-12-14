"""T91: a model supplies proposed edits in its tool call; dispatch builds the draft locally."""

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

TOOL = "documents_suggest_text"


def request():
    return {
        "operation": "proofread",
        "source": {"label": "Письмо", "format": "markdown", "text": "**Заказ**\r\nМы палучили ваш закза."},
        "edits": [{"before": "закза", "after": "заказ"}, {"before": "палучили", "after": "получили"}],
    }


def dispatch(data, *, allowed=True):
    actor = SimpleNamespace(id=718, is_active=True)
    with (
        tenant_scope(719),
        permission_scope(actor, member_grants=workspace_grants("owner") if allowed else frozenset()),
    ):
        return json.loads(asyncio.run(execute(TOOL, data)))


def test_proofread_builds_labeled_draft_from_original_spans_and_preserves_everything_else():
    spec = get_tool(TOOL)
    assert spec and spec.required_permission == "collection.source.view" and not spec.confirm
    data = request()
    digest = compute_content_hash(data["source"]["text"])
    data["source"]["expected_hash"] = digest
    snapshot = deepcopy(data)
    result = dispatch(data)
    assert result == dispatch(data)
    assert data == snapshot
    assert result["operation"] == "proofread"
    assert result["source"] == {"label": "Письмо", "format": "markdown", "content_hash": digest}
    assert result["status"] == "draft_suggestion"
    assert result["applied"] is False
    draft = result["suggestion"]
    assert "Предложение" in draft["label"]
    assert draft["format"] == "markdown"
    assert draft["text"] == "**Заказ**\r\nМы получили ваш заказ."
    assert draft["content_hash"] == compute_content_hash(draft["text"])
    assert result["changes"] == list(reversed(data["edits"]))


def test_rewrite_never_applies_a_later_replacement_to_earlier_generated_text():
    data = request()
    data["operation"] = "rewrite"
    data["source"].update(format="text", text="Иван ждёт. Борис пишет.")
    data["edits"] = [{"before": "Иван", "after": "Борис"}, {"before": "Борис", "after": "Иван"}]
    result = dispatch(data)
    assert result["operation"] == "rewrite"
    assert result["status"] == "draft_suggestion" and not result["applied"]
    assert result["suggestion"]["text"] == "Борис ждёт. Иван пишет."
    assert result["suggestion"]["format"] == "text"
    assert result["suggestion"]["label"] != dispatch(request())["suggestion"]["label"]


def test_permission_is_rechecked_before_inspecting_the_arguments():
    for data in (request(), {"source": {"document_id": 88}}):
        assert dispatch(data, allowed=False) == {"code": "permission_denied", "error": "Permission denied"}


def test_stale_copy_or_missing_anchor_returns_no_partial_draft():
    data = request()
    data["source"]["expected_hash"] = compute_content_hash("Другой текст")
    assert dispatch(data)["code"] == "document_conflict"
    data = request()
    data["edits"][1]["before"] = "not in original"
    refusal = dispatch(data)
    assert refusal["code"] == "document_conflict"
    assert set(refusal) == {"code", "error"}
    assert "закза" not in str(refusal)


def test_no_proofreading_edits_is_not_a_new_derivative():
    result = dispatch({**request(), "edits": []})
    assert result["status"] == "no_changes" and result["suggestion"] is None
    assert result["changes"] == [] and not result["applied"]


@pytest.mark.parametrize(
    "extra",
    [
        {"operation": "merge"},
        {"operation": "rewrite", "edits": []},
        {"model_id": 12},
        {"edits": [{"before": "закза", "after": "x", "url": "https://example.invalid"}]},
        {"edits": [{"before": "", "after": "new"}]},
        {"edits": [{"before": "закза", "after": "закза"}]},
        {"edits": [{"before": "а", "after": "б"}]},
        {"edits": [{"before": "закза", "after": "заказ"}, {"before": "кза", "after": "каз"}]},
        {"edits": [{"before": "закза", "after": "\x00"}]},
        {"edits": [{"before": "закза", "after": "🙂" * 4096}]},
        {"edits": [{"before": "закза", "after": "x" * 8192}]},
    ],
)
def test_invalid_or_unbounded_proposals_fail_without_echo(extra):
    refusal = dispatch({**request(), **extra})
    assert refusal["code"] in {"invalid_arguments", "invalid_request"}
    assert set(refusal) == {"code", "error"}
    assert "закза" not in str(refusal)


@pytest.mark.parametrize(
    "extra",
    [
        {"format": "docx"},
        {"text": "x" * 8193},
        {"text": "🙂" * 4097},
        {"text": " "},
        {"expected_hash": "not-a-hash"},
        {"document_id": 9},
        {"revision_id": 8},
        {"path": "/private/file"},
    ],
)
def test_ineligible_source_never_becomes_a_read(extra):
    data = request()
    data["source"].update(extra)
    refusal = dispatch(data)
    assert refusal["code"] in {"invalid_arguments", "invalid_request"}
    assert set(refusal) == {"code", "error"}
