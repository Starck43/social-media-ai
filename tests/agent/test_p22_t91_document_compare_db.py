"""P22-T91: exercise actual dispatch with the P19 isolated PostgreSQL fixture."""

import json
from copy import deepcopy

import pytest
from sqlalchemy import select

from app.agent.tools import execute
from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import has_permission_by_codename
from app.models import DocumentRevision, KnowledgeDocument
from app.types import ActionType
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.agent.test_p19_t08_document_tools_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def isolated_schema():
    require_isolated_schema()


async def _snapshot(tenant_id):
    """Compare every column, not just row counts or the current revision pointer."""
    async with async_session_maker() as session:
        snapshots = []
        for model in (KnowledgeDocument, DocumentRevision):
            table = model.__table__
            rows = await session.execute(select(table).where(table.c.tenant_id == tenant_id).order_by(table.c.id))
            snapshots.append([dict(row) for row in rows.mappings()])
        return snapshots


async def test_inline_compare_is_authorized_and_keeps_stored_documents_unchanged(document_world):
    from tests.agent.test_p19_t08_document_tools_db import create, scoped

    tenant = document_world.tenants[0]
    author, restricted = document_world.users[:2]
    assert {author.id, restricted.id} <= {
        row.user_id for row in document_world.memberships if row.tenant_id == tenant.id and row.is_active
    }
    inputs = {
        "before": {"label": "Поставщик", "format": "text", "text": "Доставка: 12 дней\nОплата: 30 дней"},
        "after": {"label": "Внутренний проект", "format": "markdown", "text": "Доставка: 15 дней\nОплата: 45 дней"},
    }
    original = deepcopy(inputs)
    with scoped(document_world, user=author):
        assert has_permission_by_codename(author, "collection.source.view")
        # Persist sentinels through the ordinary service. Only copies, never IDs,
        # reach the command. The P19 document_world fixture owns their cleanup.
        for source in inputs.values():
            await create(source["text"])
        baseline = await _snapshot(tenant.id)
        assert [len(rows) for rows in baseline] == [2, 2]

        result = json.loads(await execute("documents_compare_text", inputs))
        assert result["before"]["label"] == "Поставщик"
        assert result["after"]["label"] == "Внутренний проект"
        assert result["changes"] == [
            {"operation": "replace", "before": "Доставка: 12 дней\n", "after": "Доставка: 15 дней\n"},
            {"operation": "replace", "before": "Оплата: 30 дней", "after": "Оплата: 45 дней"},
        ]
        assert inputs == original
        assert await _snapshot(tenant.id) == baseline

    # All standard role presets include source.view. Narrow this real member's
    # effective scope just for the call, without altering reference roles.
    grants = workspace_grants("owner") - {("source", ActionType.VIEW)}
    with scoped(document_world, user=restricted, grants=grants):
        assert not has_permission_by_codename(restricted, "collection.source.view")
        refusal = json.loads(await execute("documents_compare_text", inputs))
        assert refusal == {"code": "permission_denied", "error": "Permission denied"}
    assert inputs == original
    with scoped(document_world, user=author):
        assert await _snapshot(tenant.id) == baseline
