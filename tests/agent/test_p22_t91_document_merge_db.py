"""T91: ordered inline merge leaves the P19 documents and their history intact."""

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


@pytest.mark.parametrize("source_format", ["text", "markdown"])
async def test_authorized_merge_never_changes_the_originals(document_world, source_format):
    tenant = document_world.tenants[0]
    author, restricted = document_world.users[:2]
    assert {author.id, restricted.id} <= {
        row.user_id for row in document_world.memberships if row.tenant_id == tenant.id and row.is_active
    }
    sources = [
        {"label": "Заказ", "format": source_format, "text": "Кофе: 2 кг."},
        {"label": "Условия", "format": source_format, "text": "Доставка в пятницу."},
    ]
    args = {"sources": sources}
    original = deepcopy(args)
    with scoped(document_world, user=author):
        first = await create(sources[0]["text"])
        await create(sources[1]["text"])
        baseline = await _snapshot(tenant.id)
        assert [len(rows) for rows in baseline] == [2, 2]
        result = json.loads(await execute("documents_merge_text", args))
        assert result["status"] == "merged_draft" and not result["applied"]
        assert result["draft"]["text"] == "Кофе: 2 кг.\n\nДоставка в пятницу."
        assert [s["content_hash"] for s in result["sources"]] == [compute_content_hash(s["text"]) for s in sources]
        stale = deepcopy(args)
        stale["sources"][1]["expected_hash"] = compute_content_hash("other copy")
        assert json.loads(await execute("documents_merge_text", stale))["code"] == "document_conflict"
        assert await _snapshot(tenant.id) == baseline

    grants = workspace_grants("owner") - {("source", ActionType.VIEW)}
    with scoped(document_world, user=restricted, grants=grants):
        assert json.loads(await execute("documents_merge_text", args))["code"] == "permission_denied"
    with scoped(document_world, workspace=1):
        lookup = {"sources": [sources[1], {"document_id": first.id, "revision_id": first.current_revision_id}]}
        refusal = json.loads(await execute("documents_merge_text", lookup))
        assert refusal["code"] in {"invalid_arguments", "invalid_request"}
        assert set(refusal) == {"code", "error"} and "Кофе" not in str(refusal)
    assert args == original
    with scoped(document_world, user=author):
        assert await _snapshot(tenant.id) == baseline
