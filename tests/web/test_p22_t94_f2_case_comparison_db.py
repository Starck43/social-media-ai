"""Actual PostgreSQL Cases comparison and evidence boundaries."""

import asyncio
import hashlib
from dataclasses import replace

import pytest
from sqlalchemy import delete, func, select, update

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import DocumentRevision, KnowledgeDocument, KnowledgeSnippet, TenantUser
from app.models.knowledge.case_comparison import CaseComparisonRevision
from app.services.cases.comparisons import (
    ComparisonUnavailable,
    QuoteTerms,
    StaleComparisonEvidence,
    read_case_comparison,
    store_case_comparison,
)
from app.services.knowledge.documents import document_service
from app.types import ActionType
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]
CASE_HASH = "synthetic-case-v1"


@pytest.fixture(autouse=True)
def _isolated():
    require_isolated_schema()


@pytest.fixture
async def cases_world(personal_world):  # noqa: F811
    workspace_ids = [workspace.id for workspace in personal_world.tenants]
    try:
        yield personal_world
    finally:
        async with async_session_maker() as session, session.begin():
            for model in (KnowledgeDocument, KnowledgeSnippet):
                await session.execute(delete(model).where(model.tenant_id.in_(workspace_ids)))
            for model in (CaseComparisonRevision, DocumentRevision, KnowledgeDocument, KnowledgeSnippet):
                count = await session.scalar(
                    select(func.count()).select_from(model).where(model.tenant_id.in_(workspace_ids))
                )
                assert count == 0


async def _seed_case(tenant_id: int):
    async with async_session_maker() as session, session.begin():
        case = KnowledgeSnippet(
            tenant_id=tenant_id,
            title="Synthetic fixtures",
            source_ref="fixture:case",
            context_type="case",
            revision_hash=CASE_HASH,
            excerpt="Not part of the calculation",
            acl_scope="collection.source.view",
            data_boundary="cloud",
        )
        session.add(case)
        await session.flush()
        offers = []
        for supplier, pack, price in (("A", 2, "7200"), ("B", 1, "4000")):
            doc = KnowledgeDocument(
                tenant_id=tenant_id,
                case_evidence_id=case.id,
                title=f"Synthetic quote {supplier}",
                source_ref=f"fixture:quote-{supplier}",
                acl_scope="collection.source.view",
                data_boundary="cloud",
            )
            session.add(doc)
            await session.flush()
            body = f"Fixture {supplier}, {pack} units, {price} RUB"
            rev = DocumentRevision(
                tenant_id=tenant_id,
                document_id=doc.id,
                version=1,
                body_text=body,
                content_hash="sha256:" + hashlib.sha256(body.encode()).hexdigest(),
            )
            session.add(rev)
            await session.flush()
            offers.append(QuoteTerms(doc.id, rev.id, supplier, pack, price, "RUB", "without_vat"))
        return case.id, offers


async def _save(case_id, quotes, **overrides):
    args = {"expected_case_hash": CASE_HASH, "sku": "FIXTURE-1", "requested_units": 3, "offers": quotes}
    return await store_case_comparison(case_id, **(args | overrides))


async def test_same_quote_retry_and_new_quote_revision_preserve_history(cases_world):
    tenant_id = cases_world.tenants[0].id
    actor = cases_world.users[0]
    case_id, (offer_a, offer_b) = await _seed_case(tenant_id)
    with tenant_scope(tenant_id), permission_scope(actor, is_owner=True):
        first = await _save(case_id, [offer_a, offer_b])
        retry = await _save(case_id, [offer_b, replace(offer_a, pack_price="7200.00")])
        assert first == retry and first["is_current"]
        assert first["snapshot"]["terms_source"] == "operator_entered"
        assert first["snapshot"]["offers"][0]["whole_pack_total_rub_quoted_basis"] == "14400.00"
        assert first["snapshot"]["offers"][1]["whole_pack_total_rub_quoted_basis"] == "12000.00"
        assert first["snapshot"]["offers"][0]["revision_id"] == offer_a.revision_id
        assert "Fixture A" not in repr(first)

        current = await document_service.get(offer_a.document_id)
        updated = await document_service.update(
            offer_a.document_id,
            {
                "expected_revision_id": current.current_revision_id,
                "expected_updated_at": current.updated_at,
                "body_text": "Fixture A updates terms",
            },
        )
        with pytest.raises(StaleComparisonEvidence):
            await _save(case_id, [offer_a, offer_b])
        stale = await read_case_comparison(case_id, first["id"])
        assert not stale["is_current"] and stale["snapshot"] == first["snapshot"]

        new_offers = [replace(offer_a, revision_id=updated.current_revision_id, pack_price="6500"), offer_b]
        second = await _save(case_id, new_offers)
        assert second["is_current"] and second["id"] != first["id"]
        assert second["snapshot_hash"] != first["snapshot_hash"]
        assert (await read_case_comparison(case_id, first["id"])) == stale

        with pytest.raises(StaleComparisonEvidence):
            await _save(case_id, new_offers, expected_case_hash="stale")


async def test_comparison_rechecks_case_scope_evidence_and_membership(cases_world):
    tenant_id, foreign_tenant = [workspace.id for workspace in cases_world.tenants]
    actor, foreign_actor = cases_world.users[0], cases_world.users[2]
    case_id, offers = await _seed_case(tenant_id)
    unrelated_case, unrelated_offers = await _seed_case(tenant_id)
    foreign_case, foreign_offers = await _seed_case(foreign_tenant)
    with tenant_scope(tenant_id), permission_scope(actor, is_owner=True):
        for forbidden in (unrelated_offers[0], foreign_offers[0]):
            with pytest.raises(ComparisonUnavailable):
                await _save(case_id, [offers[1], forbidden])
        original = await _save(case_id, offers, boundary="company")
        with pytest.raises(ComparisonUnavailable):
            await read_case_comparison(case_id, original["id"], boundary="cloud")
        with pytest.raises(ComparisonUnavailable):
            await read_case_comparison(unrelated_case, original["id"], boundary="company")
        assert (await read_case_comparison(case_id, original["id"], boundary="company")) == original

    with tenant_scope(foreign_tenant), permission_scope(foreign_actor, is_owner=True):
        for candidate_case in (foreign_case, case_id):
            with pytest.raises(ComparisonUnavailable):
                await read_case_comparison(candidate_case, original["id"], boundary="company")

    narrowed = workspace_grants("owner") - {("source", ActionType.VIEW)}
    with tenant_scope(tenant_id), permission_scope(actor, member_grants=narrowed):
        with pytest.raises(PermissionError):
            await read_case_comparison(case_id, original["id"], boundary="company")

    async with async_session_maker() as session, session.begin():
        await session.execute(
            update(KnowledgeDocument)
            .where(KnowledgeDocument.tenant_id == tenant_id, KnowledgeDocument.id == offers[0].document_id)
            .values(acl_scope="fixture.revoked")
        )
    with tenant_scope(tenant_id), permission_scope(actor, is_owner=True):
        with pytest.raises(ComparisonUnavailable):
            await read_case_comparison(case_id, original["id"], boundary="company")
        with pytest.raises(ComparisonUnavailable):
            await _save(case_id, offers, boundary="company")

    async with async_session_maker() as session, session.begin():
        await session.execute(
            update(TenantUser)
            .where(TenantUser.tenant_id == tenant_id, TenantUser.user_id == actor.id)
            .values(is_active=False)
        )
    with tenant_scope(tenant_id), permission_scope(actor, is_owner=True):
        with pytest.raises(PermissionError):
            await read_case_comparison(case_id, original["id"], boundary="company")


async def test_concurrent_identical_saves_keep_one_revision(cases_world):
    tenant_id = cases_world.tenants[0].id
    case_id, offers = await _seed_case(tenant_id)

    async def save_as(actor):
        with tenant_scope(tenant_id), permission_scope(actor, is_owner=True):
            return await _save(case_id, offers)

    a, b = await asyncio.gather(*(save_as(actor) for actor in cases_world.users[:2]))
    assert a == b
    async with async_session_maker() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(CaseComparisonRevision)
            .where(
                CaseComparisonRevision.tenant_id == tenant_id,
                CaseComparisonRevision.case_evidence_id == case_id,
            )
        )
        assert count == 1
