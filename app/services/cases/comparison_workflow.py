"""Cases UI and internal, non-executable review of a single immutable calculation."""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select

from app.core.database import with_db_session
from app.models import KnowledgeDocument, ModelType, Permission, TenantUser, WorkspaceRole
from app.models.actions.business_command import BusinessCommand
from app.models.knowledge.case_comparison import CaseComparisonRevision
from app.models.managers.knowledge_manager import BOUNDARIES
from app.models.tenancy.workspace_role import workspace_role_permission
from app.services.cases.comparisons import (
    ComparisonUnavailable,
    StaleComparisonEvidence,
    _case_access,
    read_case_comparison,
    store_case_comparison,
)
from app.services.commands.ledger import BusinessCommandLedger
from app.services.commands.registry import CASE_COMPARISON_REVIEW, canonical_payload_hash
from app.types import ActionType


class _ReviewLedger(BusinessCommandLedger):
    # The service below validates the snapshot and locks its sources before calling the ledger.
    _case_review = True


_ledger = _ReviewLedger()


async def _access(session, case_id, boundary, *, action=ActionType.VIEW, serialize=False):
    case, actor, scopes = await _case_access(session, case_id, boundary, write=False, serialize=serialize)
    # Intersect the request context and preset with the actual role grants in this
    # transaction. Deleting a role permission cannot race an approval commit.
    link = workspace_role_permission
    rows = (
        await session.execute(
            select(ModelType.resource_key, Permission.action_type)
            .select_from(TenantUser)
            .join(WorkspaceRole, WorkspaceRole.id == TenantUser.role_id)
            .join(link, link.c.role_id == WorkspaceRole.id)
            .join(Permission, Permission.id == link.c.permission_id)
            .join(ModelType, ModelType.id == Permission.model_type_id)
            .where(
                TenantUser.tenant_id == case.tenant_id,
                TenantUser.user_id == actor,
                TenantUser.channel == "web",
                TenantUser.is_active.is_(True),
            )
            .order_by(Permission.id)
            .with_for_update(read=True, of=(TenantUser, WorkspaceRole, link, Permission, ModelType))
        )
    ).all()
    actual = {f"{key}.{perm.db_value}" for key, perm in rows}
    allowed = set(scopes).intersection(actual) | {"public"}
    required = {"scheduling.action.view", "collection.source.view"}
    if action == ActionType.CREATE:
        required.add("scheduling.action.create")
    if action == ActionType.CONFIGURE:
        required.add("documents.approval.configure")
    if not required <= allowed or case.acl_scope not in allowed:
        raise ComparisonUnavailable("case_comparison_unavailable")
    return case, allowed


def rankings(snapshot):
    """Competition ranks (ties share rank); unknown prices never participate."""
    offers = snapshot["offers"]
    out = []
    for field in ("normalized_total_rub_no_vat", "whole_pack_total_rub_quoted_basis"):
        values = sorted(Decimal(o[field]) for o in offers if o[field] is not None)
        ranks = {amount: i for i, amount in reversed(list(enumerate(values, 1)))}
        out.append({o["document_id"]: None if o[field] is None else ranks[Decimal(o[field])] for o in offers})
    return out


async def _docs(session, case, boundary, allowed):
    return (
        await session.execute(
            select(KnowledgeDocument.id, KnowledgeDocument.title, KnowledgeDocument.current_revision_id)
            .where(
                KnowledgeDocument.tenant_id == case.tenant_id,
                KnowledgeDocument.case_evidence_id == case.id,
                KnowledgeDocument.data_boundary.in_(BOUNDARIES[boundary]),
                KnowledgeDocument.acl_scope.in_(allowed),
            )
            .order_by(KnowledgeDocument.id)
            .with_for_update(read=True)
        )
    ).all()


def _binding(view):
    snap = view["snapshot"]
    return {
        "case_id": snap["case_id"],
        "snapshot_id": view["id"],
        "snapshot_hash": view["snapshot_hash"],
        "boundary": snap["boundary"],
    }


def _target(view):
    return f"case-comparison:{view['id']}"


def _key(view):
    return f"case-comparison:{view['id']}:{view['snapshot_hash']}"


async def _command(session, case, view):
    return await session.scalar(
        select(BusinessCommand)
        .where(
            BusinessCommand.tenant_id == case.tenant_id,
            BusinessCommand.capability == CASE_COMPARISON_REVIEW,
            BusinessCommand.idempotency_key == _key(view),
        )
        .execution_options(populate_existing=True)
    )


async def _read(session, case, boundary, ids, comparison_id):
    view = await read_case_comparison(case.id, comparison_id, boundary=boundary, session=session)
    snapshot = view["snapshot"]
    if snapshot["boundary"] != boundary or any(o["document_id"] not in ids for o in snapshot["offers"]):
        raise ComparisonUnavailable("case_comparison_unavailable")
    return view


async def _newer_visible(session, case, boundary, docs, view):
    # A more restrictive/hidden snapshot is not a recency oracle. Independently
    # inspect newer snapshots for this SKU at the identical review boundary.
    stmt = (
        select(CaseComparisonRevision.id)
        .where(
            CaseComparisonRevision.tenant_id == case.tenant_id,
            CaseComparisonRevision.case_evidence_id == case.id,
            CaseComparisonRevision.sku == view["snapshot"]["sku"],
            CaseComparisonRevision.id > view["id"],
            CaseComparisonRevision.snapshot["boundary"].astext == boundary,
        )
        .order_by(CaseComparisonRevision.id.desc())
    )
    async for cid in await session.stream_scalars(stmt):
        try:
            await _read(session, case, boundary, docs, cid)
        except ComparisonUnavailable:
            continue
        return True
    return False


class ComparisonWorkflow:
    @with_db_session
    async def workspace(self, case_id, *, boundary, comparison_id=None, session=None):
        case, allowed = await _access(session, case_id, boundary)
        docs = await _docs(session, case, boundary, allowed)
        ids = {d.id for d in docs}
        current = None if comparison_id is None else await _read(session, case, boundary, ids, comparison_id)
        history = []
        # Enumerate without disclosing hidden snapshot counts. The most recent
        # 30 authorized entries are shortcuts; a saved exact URL remains valid.
        stmt = (
            select(CaseComparisonRevision.id)
            .where(
                CaseComparisonRevision.tenant_id == case.tenant_id,
                CaseComparisonRevision.case_evidence_id == case.id,
                CaseComparisonRevision.snapshot["boundary"].astext == boundary,
            )
            .order_by(CaseComparisonRevision.id.desc())
        )
        async for cid in await session.stream_scalars(stmt):
            try:
                item = current if current and cid == current["id"] else await _read(session, case, boundary, ids, cid)
            except ComparisonUnavailable:
                continue
            history.append({"id": cid, "sku": item["snapshot"]["sku"]})
            if len(history) == 30:
                break
        can_create = "scheduling.action.create" in allowed
        can_decide = "documents.approval.configure" in allowed
        command = None
        if current:
            current["eligible"] = current["evidence_is_current"] and not await _newer_visible(
                session, case, boundary, ids, current
            )
            current["normalized_ranks"], current["payable_ranks"] = rankings(current["snapshot"])
            row = await _command(session, case, current)
            if row is not None:
                command = {"id": row.id, "hash": row.payload_hash, "state": row.state}
        return dict(
            case_id=case.id,
            case_title=case.title,
            case_hash=case.revision_hash,
            docs=docs,
            history=history,
            current=current,
            command=command,
            can_create=can_create,
            can_decide=can_decide,
        )

    @with_db_session
    async def save(self, case_id, *, boundary, offers, session=None, **terms):
        case, allowed = await _access(session, case_id, boundary, action=ActionType.CREATE, serialize=True)
        docs = {d.id for d in await _docs(session, case, boundary, allowed)}
        if any(o.document_id not in docs for o in offers):
            raise ComparisonUnavailable("case_comparison_unavailable")
        return await store_case_comparison(case_id, boundary=boundary, offers=offers, session=session, **terms)

    @with_db_session
    async def review(
        self, case_id, comparison_id, *, boundary, snapshot_hash, decision=None, outcome="approved", session=None
    ):
        """Submit a reviewed calculation, or decide one exact canonical command. Never execute it."""
        if outcome not in ("approved", "cancelled") or (decision is None and outcome != "approved"):
            raise ValueError("Invalid review decision")
        action = ActionType.CREATE if decision is None else ActionType.CONFIGURE
        case, allowed = await _access(session, case_id, boundary, action=action, serialize=True)
        ids = {d.id for d in await _docs(session, case, boundary, allowed)}
        view = await _read(session, case, boundary, ids, comparison_id)
        if (
            not view["evidence_is_current"]
            or view["snapshot_hash"] != snapshot_hash
            or await _newer_visible(session, case, boundary, ids, view)
        ):
            raise StaleComparisonEvidence("case_comparison_evidence_changed")
        payload, targets = _binding(view), [_target(view)]
        digest = canonical_payload_hash(CASE_COMPARISON_REVIEW, targets, payload)
        existing = await _command(session, case, view)
        if existing is not None and (
            existing.payload != payload
            or existing.payload_hash != digest
            or existing.target_refs != targets
            or existing.connection_id is not None
        ):
            raise StaleComparisonEvidence("case_comparison_command_changed")
        if decision is None:
            if existing is None:
                result = await _ledger.preview_command(
                    capability=CASE_COMPARISON_REVIEW,
                    idempotency_key=_key(view),
                    target_refs=targets,
                    payload=payload,
                    preview_snapshot={"summary": "Internal comparison review only"},
                    session=session,
                )
                return result["id"]
            return existing.id
        if existing is None or decision != (existing.id, digest):
            raise StaleComparisonEvidence("case_comparison_command_changed")
        if existing.state == outcome and (outcome == "cancelled" or existing.approved_payload_hash == digest):
            return existing.id
        if existing.state != "previewed":
            raise StaleComparisonEvidence("case_comparison_command_changed")
        if outcome == "approved":
            await _ledger.approve_command(existing.id, expected_payload_hash=digest, session=session)
        else:
            await _ledger.reject_command(existing.id, session=session)
        return existing.id


comparison_workflow = ComparisonWorkflow()
