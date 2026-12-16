"""Unrouted diagnostics for a proposed VK finalization evidence contract.

These values describe facts a future protected store must supply. They do not
prove those facts. There is no producer, trust adapter, grant or consume API.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum, auto
from re import fullmatch
from uuid import UUID


class Gap(Enum):
    NO_TRUST_SOURCE = auto()
    BINDING = auto()
    FINALIZATION = auto()
    REVIEW = auto()
    ROLE_SEPARATION = auto()
    CURRENT_STATE = auto()


class Role(Enum):
    ISSUER = auto()
    REVIEWER = auto()


class UseState(Enum):
    UNKNOWN = auto()
    UNUSED = auto()
    CONSUMED = auto()


@dataclass(frozen=True, slots=True, repr=False)
class SearchBinding:
    # A personal VK login, for the one SEARCH method under this contract.
    tenant_id: int
    owner_id: int
    credential_id: int
    generation: UUID
    vk_subject_id: int
    vk_app_id: str
    method: str
    policy_revision: UUID
    effective_scopes: frozenset[str]
    required_scopes: frozenset[str]


@dataclass(frozen=True, slots=True, repr=False)
class IssuerStatement:
    finalization_id: UUID
    binding: SearchBinding
    finalizer_id: UUID
    issuer_id: UUID
    role: Role
    committed_at: datetime
    issued_at: datetime
    expires_at: datetime
    # A real store may mark this only for a finalized authorization-code exchange.
    # Refresh, administrative writes and imported credentials cannot set it.
    authorization_code_finalized: bool


@dataclass(frozen=True, slots=True, repr=False)
class ReviewStatement:
    finalization_id: UUID
    binding: SearchBinding
    issuer_id: UUID
    reviewer_id: UUID
    role: Role
    reviewed_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True, repr=False)
class CurrentObservation:
    finalization_id: UUID
    binding: SearchBinding
    observed_at: datetime
    active: bool
    revoked: bool
    use: UseState


def _id(value: UUID) -> bool:
    return type(value) is UUID and value.int != 0


def _utc(value: datetime) -> bool:
    return type(value) is datetime and value.tzinfo is timezone.utc


def _scopes(values: frozenset[str]) -> bool:
    return (
        type(values) is frozenset
        and 0 < len(values) <= 64
        and all(type(s) is str and fullmatch(r"[a-z][a-z0-9_.]{0,63}", s) for s in values)
    )


def _binding(binding: SearchBinding) -> bool:
    return (
        type(binding) is SearchBinding
        and all(
            type(key) is int and key > 0
            for key in (binding.tenant_id, binding.owner_id, binding.credential_id, binding.vk_subject_id)
        )
        and _id(binding.policy_revision)
        and _id(binding.generation)
        and type(binding.vk_app_id) is str
        and fullmatch(r"[1-9][0-9]{0,19}", binding.vk_app_id) is not None
        and type(binding.method) is str
        and binding.method == "newsfeed.search"
        and _scopes(binding.effective_scopes)
        and _scopes(binding.required_scopes)
        and binding.required_scopes <= binding.effective_scopes
    )


def evidence_gaps(
    expected: SearchBinding,
    issuer: IssuerStatement | None,
    review: ReviewStatement | None,
    current: CurrentObservation | None,
    *,
    now: datetime,
) -> frozenset[Gap]:
    """Assess only record shape/consistency. Even a complete packet is HOLD."""
    gaps = {Gap.NO_TRUST_SOURCE}
    if not _binding(expected):
        gaps.add(Gap.BINDING)
    if not _utc(now) or Gap.BINDING in gaps:
        return frozenset((*gaps, Gap.FINALIZATION, Gap.REVIEW, Gap.CURRENT_STATE))

    if (
        type(issuer) is not IssuerStatement
        or not _id(issuer.finalization_id)
        or not _binding(issuer.binding)
        or issuer.binding != expected
        or issuer.authorization_code_finalized is not True
        or not all(_utc(t) for t in (issuer.committed_at, issuer.issued_at, issuer.expires_at))
        or not issuer.committed_at <= issuer.issued_at <= now < issuer.expires_at
    ):
        return frozenset((*gaps, Gap.FINALIZATION, Gap.REVIEW, Gap.CURRENT_STATE))
    if (
        type(review) is not ReviewStatement
        or not _id(review.finalization_id)
        or review.finalization_id != issuer.finalization_id
        or not _binding(review.binding)
        or review.binding != expected
        or not all(_utc(t) for t in (review.reviewed_at, review.expires_at))
        or not issuer.issued_at <= review.reviewed_at <= now < review.expires_at <= issuer.expires_at
    ):
        return frozenset((*gaps, Gap.REVIEW, Gap.CURRENT_STATE))
    if not (
        issuer.role is Role.ISSUER
        and review.role is Role.REVIEWER
        and all(_id(key) for key in (issuer.finalizer_id, issuer.issuer_id, review.reviewer_id, review.issuer_id))
        and len({issuer.finalizer_id, issuer.issuer_id, review.reviewer_id}) == 3
        and review.issuer_id == issuer.issuer_id
    ):
        gaps.add(Gap.ROLE_SEPARATION)
    if not (
        type(current) is CurrentObservation
        and _id(current.finalization_id)
        and current.finalization_id == issuer.finalization_id
        and _binding(current.binding)
        and current.binding == expected
        and _utc(current.observed_at)
        and review.reviewed_at <= current.observed_at <= now
        and current.active is True
        and current.revoked is False
        and current.use is UseState.UNUSED
    ):
        gaps.add(Gap.CURRENT_STATE)
    return frozenset(gaps)
