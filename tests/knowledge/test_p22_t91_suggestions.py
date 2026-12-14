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


def test_edit_limit_refuses_the_whole_draft_and_deletion_cannot_erase_the_only_content():
    edits = [{"before": f"[{i}]", "after": "-"} for i in range(65)]
    data = request()
    data["source"]["text"] = "".join(edit["before"] for edit in edits)
    assert dispatch({**data, "edits": edits[:64]})["suggestion"]["text"] == "-" * 64 + "[64]"
    assert dispatch({**data, "edits": edits})["code"] == "invalid_request"
    erase = [{"before": data["source"]["text"], "after": ""}]
    assert dispatch({**data, "edits": erase})["code"] == "invalid_request"


def test_chat_loop_only_exposes_tool_to_authorized_member_and_returns_labeled_rewrite(monkeypatch):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from app.agent import runtime
    from app.agent.identity import RuntimeIdentity

    actor = SimpleNamespace(id=718, is_active=True)
    identity = RuntimeIdentity(
        tenant_id=719,
        user_id=718,
        membership_id=720,
        channel="web",
        chat_id="718",
        external_user_id="718",
        membership_role_id=1,
        user_role_id=1,
        is_owner=False,
        user=actor,
        ai_chat_enabled=True,
        member_grants=workspace_grants("owner"),
    )
    session = SimpleNamespace(
        id=721, is_active=True, tenant_id=719, channel="web", chat_id="718", append=AsyncMock(), touch=AsyncMock()
    )
    original = "Просим вас осуществить оплату в течение 10 дней."
    rewritten = "Пожалуйста, оплатите в течение 10 дней."
    args = {
        "source": {"label": "Письмо", "format": "text", "text": original},
        "operation": "rewrite",
        "edits": [{"before": "Просим вас осуществить оплату", "after": "Пожалуйста, оплатите"}],
    }
    # External model and DB-backed membership, session and cap boundaries only.
    fresh = AsyncMock(return_value=identity)
    cap = AsyncMock(return_value=None)
    monkeypatch.setattr(runtime, "refresh_runtime_identity", fresh)
    monkeypatch.setattr(runtime, "tenant_daily_cost_limit", cap)

    async def model(messages, specs, *, budget):
        assert budget is None
        assert TOOL in {spec["function"]["name"] for spec in specs}
        if len(messages) == 1:
            assert messages[0]["content"] == "Перепиши проще: " + original
            return {"tool_calls": [{"id": "suggest", "name": TOOL, "arguments": args}]}
        assert messages[-1]["role"] == "tool" and messages[-1]["tool_call_id"] == "suggest"
        result = json.loads(messages[-1]["content"])
        assert result["status"] == "draft_suggestion" and not result["applied"]
        assert result["source"]["content_hash"] == compute_content_hash(original)
        return {"content": result["suggestion"]["label"] + "\n" + result["suggestion"]["text"]}

    chat = AsyncMock(side_effect=model)
    monkeypatch.setattr(runtime, "_chat", chat)
    messages = [{"role": "user", "content": "Перепиши проще: " + original}]
    with tenant_scope(719):
        denied = runtime.tool_specs_for(replace(identity, member_grants=frozenset()))
        assert TOOL not in {spec["function"]["name"] for spec in denied}
        reply = asyncio.run(runtime._run_tool_loop(session, messages, runtime.tool_specs_for(identity), None, identity))
    assert reply == "Предложение: новая редакция\n" + rewritten
    assert chat.await_count == 2  # normal proposal + answer, no nested model
    assert [call.args[0] for call in fresh.await_args_list] == [identity] * 3
    assert [call.args[0] for call in cap.await_args_list] == [719, 719]
    assert [call.args[0] for call in session.append.await_args_list] == ["assistant", "tool", "assistant"]
    session.touch.assert_awaited_once()
