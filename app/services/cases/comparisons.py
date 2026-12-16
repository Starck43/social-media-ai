"""Store and reopen internal Cases calculations without granting approval authority."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select

from app.core.access_catalog import RESOURCES, workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import get_current_user, has_permission
from app.models import DocumentRevision, KnowledgeDocument, KnowledgeSnippet
from app.models.knowledge.case_comparison import CaseComparisonRevision
from app.models.managers.knowledge_manager import BOUNDARIES
from app.services.cases.calculator import PACK_COMPARISON_FORMULA, CalculationInputError, compare_whole_pack_quote
from app.services.workspace.task_surface import actor_identity
from app.types import ActionType

MAX_OFFERS = 8


class ComparisonUnavailable(LookupError):
    """Case, comparison or all its pinned evidence is not visible."""


class StaleComparisonEvidence(ValueError):
    """The evidence changed before an authorized save."""


@dataclass(frozen=True)
class QuoteTerms:
    document_id: int
    revision_id: int
    supplier: str
    units_per_pack: int
    pack_price: Decimal | int | str | None
    currency: str
    vat_mode: str
    fx_to_rub: Decimal | int | str | None = None
    vat_rate_percent: Decimal | int | str | None = None


def _positive_id(value: int) -> bool:
    return type(value) is int and 0 < value <= 2_147_483_647


def _label(value: str, name: str) -> str:
    if not isinstance(value, str) or not 0 < len(value.strip()) <= 120 or "\x00" in value:
        raise CalculationInputError(f"Invalid {name}.")
    return value.strip()


def _hash(snapshot: dict) -> str:
    encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


async def _case_access(session, case_id: int, boundary: str, *, write: bool):
    if not _positive_id(case_id) or boundary not in BOUNDARIES:
        raise ComparisonUnavailable("case_comparison_unavailable")
    action = ActionType.CREATE if write else ActionType.VIEW
    tenant, actor, role = await actor_identity(session, "botaction", action)
    user = get_current_user()
    grants = workspace_grants(role)
    if (
        ("botaction", ActionType.VIEW) not in grants
        or ("source", ActionType.VIEW) not in grants
        or not has_permission(user, "botaction", action)
        or not has_permission(user, "botaction", ActionType.VIEW)
        or not has_permission(user, "source", ActionType.VIEW)
    ):
        raise PermissionError("case_comparison_denied")
    scopes = (
        "public",
        *(
            f"{resource.key}.{action.db_value}"
            for resource in RESOURCES
            if resource.workspace
            for action in resource.actions
            if (resource.model_name, action) in grants and has_permission(user, resource.model_name, action)
        ),
    )
    case = await session.scalar(
        select(KnowledgeSnippet)
        .where(
            KnowledgeSnippet.id == case_id,
            KnowledgeSnippet.tenant_id == tenant,
            KnowledgeSnippet.context_type == "case",
            KnowledgeSnippet.acl_scope.in_(scopes),
            KnowledgeSnippet.data_boundary.in_(BOUNDARIES[boundary]),
        )
        .with_for_update(read=not write, key_share=write)
        .execution_options(populate_existing=True)
    )
    if case is None:
        raise ComparisonUnavailable("case_comparison_unavailable")
    return case, actor, scopes


async def _visible_pins(session, case, boundary: str, scopes: tuple[str, ...], pins: list[tuple[int, int]]):
    stmt = (
        select(
            KnowledgeDocument.id,
            KnowledgeDocument.current_revision_id,
            DocumentRevision.id,
            DocumentRevision.content_hash,
        )
        .join(
            DocumentRevision,
            (KnowledgeDocument.tenant_id == DocumentRevision.tenant_id)
            & (KnowledgeDocument.id == DocumentRevision.document_id),
        )
        .where(
            KnowledgeDocument.tenant_id == case.tenant_id,
            KnowledgeDocument.case_evidence_id == case.id,
            KnowledgeDocument.acl_scope.in_(scopes),
            KnowledgeDocument.data_boundary.in_(BOUNDARIES[boundary]),
            DocumentRevision.id.in_([revision_id for _, revision_id in pins]),
        )
        .order_by(KnowledgeDocument.id, DocumentRevision.id)
        .with_for_update(read=True, of=(KnowledgeDocument, DocumentRevision))
    )
    visible = {
        (doc_id, revision_id): (current_revision_id, digest)
        for doc_id, current_revision_id, revision_id, digest in (await session.execute(stmt)).all()
    }
    if visible.keys() != set(pins):
        raise ComparisonUnavailable("case_comparison_unavailable")
    return visible


async def _is_latest(session, row: CaseComparisonRevision) -> bool:
    top = await session.scalar(
        select(CaseComparisonRevision.id)
        .where(
            CaseComparisonRevision.tenant_id == row.tenant_id,
            CaseComparisonRevision.case_evidence_id == row.case_evidence_id,
            CaseComparisonRevision.sku == row.sku,
        )
        .order_by(CaseComparisonRevision.id.desc())
        .limit(1)
    )
    return top == row.id


def _view(row: CaseComparisonRevision, *, is_current: bool) -> dict:
    return {
        "id": row.id,
        "snapshot_hash": row.snapshot_hash,
        "is_current": is_current,
        "snapshot": deepcopy(row.snapshot),
    }


async def store_case_comparison(
    case_id: int,
    *,
    expected_case_hash: str,
    sku: str,
    requested_units: int,
    offers: Sequence[QuoteTerms],
    boundary: str = "cloud",
    session=None,
) -> dict:
    """Append quoted terms entered by an operator; never approve or purchase."""
    if session is None:
        async with async_session_maker() as owned, owned.begin():
            return await store_case_comparison(
                case_id,
                expected_case_hash=expected_case_hash,
                sku=sku,
                requested_units=requested_units,
                offers=offers,
                boundary=boundary,
                session=owned,
            )
    case, actor, scopes = await _case_access(session, case_id, boundary, write=True)
    if not 2 <= len(offers) <= MAX_OFFERS:
        raise CalculationInputError(f"Provide 2 to {MAX_OFFERS} quotes.")
    if any(not (_positive_id(offer.document_id) and _positive_id(offer.revision_id)) for offer in offers):
        raise ComparisonUnavailable("case_comparison_unavailable")
    ordered = sorted(offers, key=lambda offer: offer.document_id)
    if len({offer.document_id for offer in ordered}) != len(ordered):
        raise CalculationInputError("Provide one quote per document.")
    pins = [(offer.document_id, offer.revision_id) for offer in ordered]
    visible = await _visible_pins(session, case, boundary, scopes, pins)
    if expected_case_hash != case.revision_hash or any(visible[pin][0] != pin[1] for pin in pins):
        raise StaleComparisonEvidence("case_comparison_evidence_changed")
    sku = _label(sku, "SKU")
    snapshot = {
        "case_id": case.id,
        "case_revision_hash": case.revision_hash,
        "boundary": boundary,
        "sku": sku,
        "requested_units": requested_units,
        "formula": PACK_COMPARISON_FORMULA,
        "terms_source": "operator_entered",
        "offers": [
            {
                "document_id": offer.document_id,
                "revision_id": offer.revision_id,
                "revision_hash": visible[(offer.document_id, offer.revision_id)][1],
                "supplier": _label(offer.supplier, "supplier"),
                **compare_whole_pack_quote(
                    requested_units=requested_units,
                    units_per_pack=offer.units_per_pack,
                    pack_price=offer.pack_price,
                    currency=offer.currency,
                    vat_mode=offer.vat_mode,
                    fx_to_rub=offer.fx_to_rub,
                    vat_rate_percent=offer.vat_rate_percent,
                ),
            }
            for offer in ordered
        ],
    }
    digest = _hash(snapshot)
    row = await session.scalar(
        select(CaseComparisonRevision).where(
            CaseComparisonRevision.tenant_id == case.tenant_id,
            CaseComparisonRevision.case_evidence_id == case.id,
            CaseComparisonRevision.snapshot_hash == digest,
        )
    )
    if row is not None:
        return _view(row, is_current=await _is_latest(session, row))
    row = CaseComparisonRevision(
        tenant_id=case.tenant_id,
        case_evidence_id=case.id,
        created_by=actor,
        sku=sku,
        snapshot_hash=digest,
        snapshot=snapshot,
    )
    session.add(row)
    await session.flush()
    return _view(row, is_current=True)


async def read_case_comparison(case_id: int, comparison_id: int, *, boundary: str = "cloud", session=None) -> dict:
    if session is None:
        async with async_session_maker() as owned, owned.begin():
            return await read_case_comparison(case_id, comparison_id, boundary=boundary, session=owned)
    case, _, scopes = await _case_access(session, case_id, boundary, write=False)
    if not _positive_id(comparison_id):
        raise ComparisonUnavailable("case_comparison_unavailable")
    row = await session.scalar(
        select(CaseComparisonRevision)
        .where(
            CaseComparisonRevision.tenant_id == case.tenant_id,
            CaseComparisonRevision.case_evidence_id == case.id,
            CaseComparisonRevision.id == comparison_id,
        )
        .execution_options(populate_existing=True)
    )
    if (
        row is None
        or row.snapshot.get("boundary") not in BOUNDARIES[boundary]
        or _hash(row.snapshot) != row.snapshot_hash
    ):
        raise ComparisonUnavailable("case_comparison_unavailable")
    offers = row.snapshot["offers"]
    pins = [(offer["document_id"], offer["revision_id"]) for offer in offers]
    visible = await _visible_pins(session, case, boundary, scopes, pins)
    if any(visible[pin][1] != offer["revision_hash"] for pin, offer in zip(pins, offers, strict=True)):
        raise ComparisonUnavailable("case_comparison_unavailable")
    is_current = (
        row.snapshot["case_revision_hash"] == case.revision_hash
        and all(visible[pin][0] == pin[1] for pin in pins)
        and await _is_latest(session, row)
    )
    return _view(row, is_current=is_current)
