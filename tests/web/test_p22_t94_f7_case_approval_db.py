"""Exact snapshot review, concurrency and denial in an isolated PostgreSQL schema."""

import asyncio
from dataclasses import replace

import pytest
from sqlalchemy import delete, select, text, update

from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import ActionAuditEvent, DocumentRevision, KnowledgeDocument, KnowledgeSnippet, TenantUser
from app.models.actions.business_command import BusinessCommand
from app.services.cases.comparison_workflow import comparison_workflow as workflow
from app.services.cases.comparisons import ComparisonUnavailable, QuoteTerms, StaleComparisonEvidence
from app.services.commands.ledger import CommandDenied, CommandNotFound, command_ledger
from app.services.commands.registry import CASE_COMPARISON_REVIEW
from app.services.knowledge.documents import compute_content_hash
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]


@pytest.fixture
async def quote_case(personal_world):
    require_isolated_schema()
    tenant = personal_world.tenants[0].id
    async with async_session_maker() as s, s.begin():
        case = KnowledgeSnippet(
            tenant_id=tenant,
            context_type="case",
            title="Synthetic",
            revision_hash="F7",
            excerpt="Synthetic quote attachments",
            source_ref="fixture:case",
            acl_scope="public",
            data_boundary="cloud",
        )
        s.add(case)
        await s.flush()
        offers = []
        for i, pack, price in [(1, 12, "11520"), (2, 1, "1200"), (3, 1, None)]:
            doc = KnowledgeDocument(
                tenant_id=tenant,
                case_evidence_id=case.id,
                title=f"Fixture {i}",
                source_ref=f"fixture:document:{i}",
                acl_scope="public",
                data_boundary="cloud",
            )
            s.add(doc)
            await s.flush()
            rev = DocumentRevision(
                tenant_id=tenant,
                document_id=doc.id,
                version=1,
                body_text=f"Fixture {i}",
                content_hash=compute_content_hash(f"Fixture {i}"),
            )
            s.add(rev)
            await s.flush()
            offers.append(
                QuoteTerms(doc.id, rev.id, f"Offer {i}", pack, price, "RUB", "with_vat", vat_rate_percent="20")
            )
    yield personal_world, tenant, case.id, offers
    async with async_session_maker() as s, s.begin():
        # Use the same transaction-local retention marker as fixture teardown in
        # the isolated test schema. Never disable a trigger or touch another tenant.
        await s.execute(text("select set_config('app.action_audit_retention', 'on', true)"))
        await s.execute(delete(ActionAuditEvent).where(ActionAuditEvent.tenant_id == tenant))
        await s.execute(delete(BusinessCommand).where(BusinessCommand.tenant_id == tenant))
        await s.execute(delete(KnowledgeDocument).where(KnowledgeDocument.tenant_id == tenant))
        await s.execute(delete(KnowledgeSnippet).where(KnowledgeSnippet.tenant_id == tenant))


async def save(cid, offers, boundary="cloud"):
    return await workflow.save(
        cid, boundary=boundary, expected_case_hash="F7", sku="SKU", requested_units=7, offers=offers
    )


async def test_retry_cross_actor_decision_and_no_generic_order(quote_case):
    world, tenant, cid, offers = quote_case

    async def submit(actor):
        with tenant_scope(tenant), permission_scope(actor, is_owner=True):
            view = await save(cid, offers)
            command = await workflow.review(cid, view["id"], boundary="cloud", snapshot_hash=view["snapshot_hash"])
            return view, command

    a, b = await asyncio.gather(*[submit(actor) for actor in world.users[:2]])
    assert a == b
    view, command = a
    with tenant_scope(tenant), permission_scope(world.users[0], is_owner=True):
        ws = await workflow.workspace(cid, boundary="cloud", comparison_id=view["id"])
        assert ws["current"]["eligible"] and ws["command"]["id"] == command
        decision = (command, ws["command"]["hash"])
        kwargs = dict(boundary="cloud", snapshot_hash=view["snapshot_hash"], decision=decision)
        assert await workflow.review(cid, view["id"], **kwargs) == command
        assert await workflow.review(cid, view["id"], **kwargs) == command
        with pytest.raises(StaleComparisonEvidence):
            await workflow.review(cid, view["id"], outcome="cancelled", **kwargs)
        with pytest.raises(CommandDenied):
            await command_ledger.preview_command(
                capability=CASE_COMPARISON_REVIEW, target_refs=["arbitrary"], payload={}, idempotency_key="manual"
            )
        for fn in [command_ledger.get_command, command_ledger.reject_command, command_ledger.execute_command]:
            with pytest.raises(CommandNotFound):
                await fn(command)
        with pytest.raises(CommandNotFound):
            await command_ledger.approve_command(command, expected_payload_hash=decision[1])
        assert command not in [x["id"] for x in (await command_ledger.list_commands())["items"]]
        async with async_session_maker() as s:
            cmds = (await s.scalars(select(BusinessCommand).where(BusinessCommand.tenant_id == tenant))).all()
            assert len(cmds) == 1 and cmds[0].state == "approved" and cmds[0].executed_at is None


async def test_new_terms_or_quote_revision_require_new_review(quote_case):
    world, tenant, cid, offers = quote_case
    with tenant_scope(tenant), permission_scope(world.users[0], is_owner=True):
        old = await save(cid, offers)
        oldid = await workflow.review(cid, old["id"], boundary="cloud", snapshot_hash=old["snapshot_hash"])
        oldws = await workflow.workspace(cid, boundary="cloud", comparison_id=old["id"])
        new = await save(cid, [replace(offers[0], pack_price="11521"), *offers[1:]])
        assert old["id"] != new["id"]
        with pytest.raises(StaleComparisonEvidence):
            await workflow.review(
                cid,
                old["id"],
                boundary="cloud",
                snapshot_hash=old["snapshot_hash"],
                decision=(oldid, oldws["command"]["hash"]),
            )
        async with async_session_maker() as s, s.begin():
            s.add(
                DocumentRevision(
                    tenant_id=tenant,
                    document_id=offers[0].document_id,
                    version=2,
                    body_text="Synthetic revision two",
                    content_hash=compute_content_hash("Synthetic revision two"),
                )
            )
        history = await workflow.workspace(cid, boundary="cloud", comparison_id=old["id"])
        assert history["current"]["snapshot"] == old["snapshot"] and not history["current"]["evidence_is_current"]
        with pytest.raises(StaleComparisonEvidence):
            await workflow.review(cid, new["id"], boundary="cloud", snapshot_hash=new["snapshot_hash"])
        async with async_session_maker() as s:
            assert (await s.get(BusinessCommand, oldid)).state == "previewed"


async def test_changed_authority_and_foreign_evidence_do_not_write(quote_case):
    world, tenant, cid, offers = quote_case
    with tenant_scope(tenant), permission_scope(world.users[0], is_owner=True):
        snap = await save(cid, offers)
        local = await save(cid, [replace(offers[0], supplier="Restricted"), *offers[1:]], boundary="company")
        ws = await workflow.workspace(cid, boundary="cloud", comparison_id=snap["id"])
        assert ws["current"]["eligible"] and local["id"] not in [h["id"] for h in ws["history"]]
        with pytest.raises(ComparisonUnavailable):
            await workflow.workspace(cid, boundary="cloud", comparison_id=local["id"])
        cmd = await workflow.review(cid, snap["id"], boundary="cloud", snapshot_hash=snap["snapshot_hash"])
        ws = await workflow.workspace(cid, boundary="cloud", comparison_id=snap["id"])
        kw = dict(boundary="cloud", snapshot_hash=snap["snapshot_hash"], decision=(cmd, ws["command"]["hash"]))
        async with async_session_maker() as s, s.begin():
            await s.execute(
                update(KnowledgeDocument)
                .where(KnowledgeDocument.id == offers[0].document_id)
                .values(acl_scope="unavailable")
            )
        with pytest.raises(ComparisonUnavailable):
            await workflow.review(cid, snap["id"], **kw)
        with pytest.raises(ComparisonUnavailable):
            await workflow.workspace(cid, boundary="cloud", comparison_id=snap["id"])
        assert not (await workflow.workspace(cid, boundary="cloud"))["history"]
        async with async_session_maker() as s, s.begin():
            await s.execute(
                update(KnowledgeDocument)
                .where(KnowledgeDocument.id == offers[0].document_id)
                .values(acl_scope="public")
            )
            await s.execute(
                update(TenantUser)
                .where(TenantUser.tenant_id == tenant, TenantUser.user_id == world.users[0].id)
                .values(is_active=False)
            )
        with pytest.raises((ComparisonUnavailable, PermissionError)):
            await workflow.review(cid, snap["id"], **kw)
    with tenant_scope(world.tenants[1].id), permission_scope(world.users[2], is_owner=True):
        with pytest.raises(ComparisonUnavailable):
            await workflow.review(cid, snap["id"], **kw)
    async with async_session_maker() as s:
        assert (await s.get(BusinessCommand, cmd)).state == "previewed"
