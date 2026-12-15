"""No issuer or production trust roots. An epoch or a matching payer is never a grant."""

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from app.services.social.vk_access import VKAccessSnapshot, VKSelection, decide_vk_access

METHODS = frozenset({"wall.get", "users.get", "groups.getById", "newsfeed.search"})


class Hold(Exception):
    """Fail closed, including when no independently reviewed policy exists."""


def require(condition):
    if not condition:
        raise Hold


def _scalar(value):
    if isinstance(value, UUID):
        return value.hex
    if isinstance(value, datetime) and value.utcoffset() is not None:
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds")
    raise Hold


def encode(purpose, *values):
    return json.dumps(
        ["private/vk.posts.read/user/SEARCH/v1", purpose, *values],
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
        default=_scalar,
    ).encode()


def digest(purpose, *values):
    return sha256(encode(purpose, *values)).hexdigest()


@dataclass(frozen=True)
class Target:
    tenant: int
    principal: int
    task: int
    revision: int
    binding: str
    source: int
    credential: int


@dataclass(frozen=True)
class Review:
    """Reconstructed from the locked cohort, not supplied by a caller."""

    target: Target
    decision: UUID
    reviewer: int
    issued: datetime
    expires: datetime
    version: int
    schedule: int
    alias: int
    first_due: datetime
    definition: str
    inventory: str
    epoch: UUID
    subject: int
    application: int
    grant_expiry: datetime

    def success(self, policy):
        t = self.target
        return encode(
            "finalized-oauth-success",
            t.tenant,
            t.principal,
            t.credential,
            self.epoch,
            self.subject,
            self.application,
            self.grant_expiry,
            policy.mapping,
        )

    def columns(self, policy):
        t = self.target
        authority = sha256(self.success(policy)).hexdigest()
        return dict(
            decision_id=self.decision,
            contract_version=1,
            tenant_id=t.tenant,
            task_id=t.task,
            revision=t.revision,
            binding_name=t.binding,
            principal_id=t.principal,
            reviewer_id=self.reviewer,
            source_id=t.source,
            credential_id=t.credential,
            credential_epoch=self.epoch,
            decided_at=self.issued,
            expires_at=self.expires,
            definition_sha256=self.definition,
            authority_sha256=authority,
            evidence_sha256=digest("independent-review", asdict(self), authority),
        )


@dataclass(frozen=True, repr=False)
class Witness:
    decision: UUID
    success: bytes
    consent: bytes


@dataclass(frozen=True, repr=False)
class Approval:
    operator: bytes
    reviewer: bytes

    def commitment(self):
        return sha256(self.operator + self.reviewer).hexdigest()


@dataclass(frozen=True, repr=False)
class Policy:
    """Trust anchors and exact provider scope mapping must be independently provisioned."""

    issuer: Ed25519PublicKey
    operator: Ed25519PublicKey
    reviewer: Ed25519PublicKey
    tenant: int
    operator_id: int
    reviewer_id: int
    mapping: tuple[tuple[str, str], ...]

    @staticmethod
    def _verify(public_key, signature, payload):
        require(type(signature) is bytes and len(signature) == 64)
        try:
            public_key.verify(signature, payload)
        except InvalidSignature:
            raise Hold from None

    def verify(self, review, witness, now):
        t = review.target
        ids = (
            t.tenant,
            t.principal,
            t.task,
            t.source,
            t.credential,
            t.revision,
            review.subject,
            review.application,
            review.schedule,
            review.alias,
            review.version,
            review.reviewer,
            self.tenant,
            self.operator_id,
            self.reviewer_id,
        )
        require(all(type(i) is int and i > 0 for i in ids))
        require(t.binding == "vk" and t.revision == 1)
        require(
            t.tenant == self.tenant
            and t.principal == self.operator_id
            and review.reviewer == self.reviewer_id != t.principal
        )
        require(len({key.public_bytes_raw() for key in (self.issuer, self.operator, self.reviewer)}) == 3)
        require(tuple(m for m, _ in self.mapping) == tuple(sorted(METHODS)))
        require(all(type(scope) is str and scope.strip() == scope and scope for _, scope in self.mapping))
        require(
            isinstance(review.epoch, UUID) and isinstance(review.decision, UUID) and review.decision == witness.decision
        )
        require(review.issued <= now < review.expires <= min(review.grant_expiry, review.issued + timedelta(hours=1)))
        self._verify(self.issuer, witness.success, review.success(self))
        columns = review.columns(self)
        self._verify(self.reviewer, witness.consent, encode("grant-revision", columns["evidence_sha256"]))
        snapshot = VKAccessSnapshot(
            tenant_id=t.tenant,
            mode="user",
            credential_id=t.credential,
            owner_user_id=t.principal,
            expires_at=review.grant_expiry,
            allowed_methods=METHODS,
            granted_scopes=frozenset(scope for _, scope in self.mapping),
            method_scopes={m: frozenset({scope}) for m, scope in self.mapping},
        )
        result = decide_vk_access(
            VKSelection("user", t.credential),
            snapshot,
            tenant_id=t.tenant,
            active_member_ids=frozenset({t.principal}),
            required_methods=METHODS,
            now=now,
        )
        require(result.allowed)
        return columns

    def movement(self, intent, approvals):
        payload = encode("once", intent)
        self._verify(self.operator, approvals.operator, payload)
        self._verify(self.reviewer, approvals.reviewer, payload)


def reviewed_policy() -> Policy:
    # Deliberately not configurable by a route, environment variable, DB row or caller.
    # Activation requires separately reviewed issuer, revocation and custody provisioning.
    raise Hold
