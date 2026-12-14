"""P22-T91: verify read-only draft suggestions with the existing isolated P19 fixture."""

import json
from copy import deepcopy

import pytest

from app.agent.tools import execute
from app.core.access_catalog import workspace_grants
from app.services.knowledge.documents import compute_content_hash
from app.types import ActionType
from tests.agent.test_p19_t08_document_tools_db import create, scoped
from tests.agent.test_p22_t91_document_compare_db import _snapshot
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.agent.test_p19_t08_document_tools_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def isolated_schema():
    require_isolated_schema()


@pytest.mark.parametrize(
    ("operation", "replacement"),
    [("proofread", "получили"), ("rewrite", "уже приняли")],
)
async def test_member_drafts_do_not_change_documents_or_revisions(document_world, operation, replacement):
    tenant = document_world.tenants[0]
    author, restricted = document_world.users[:2]
    assert {author.id, restricted.id} <= {
        row.user_id for row in document_world.memberships if row.tenant_id == tenant.id and row.is_active
    }
    text = "Мы палучили заказ."
    args = {
        "operation": operation,
        "source": {"label": "Письмо", "format": "text", "text": text, "expected_hash": compute_content_hash(text)},
        "edits": [{"before": "палучили", "after": replacement}],
    }
    original = deepcopy(args)
    with scoped(document_world, user=author):
        doc = await create(text)
        baseline = await _snapshot(tenant.id)
        assert [len(rows) for rows in baseline] == [1, 1]
        result = json.loads(await execute("documents_suggest_text", args))
        assert result["status"] == "draft_suggestion" and not result["applied"]
        assert result["suggestion"]["text"] == f"Мы {replacement} заказ."
        assert result["source"]["content_hash"] == compute_content_hash(text)
        stale = {**args, "source": {**args["source"], "text": text + "!"}}
        assert json.loads(await execute("documents_suggest_text", stale))["code"] == "document_conflict"
        assert await _snapshot(tenant.id) == baseline

    grants = workspace_grants("owner") - {("source", ActionType.VIEW)}
    with scoped(document_world, user=restricted, grants=grants):
        assert json.loads(await execute("documents_suggest_text", args))["code"] == "permission_denied"
    with scoped(document_world, workspace=1):
        lookup = {**args, "source": {"document_id": doc.id, "revision_id": doc.current_revision_id}}
        refusal = json.loads(await execute("documents_suggest_text", lookup))
        assert refusal["code"] in {"invalid_arguments", "invalid_request"}
        assert text not in str(refusal)
    assert args == original
    with scoped(document_world, user=author):
        assert await _snapshot(tenant.id) == baseline
