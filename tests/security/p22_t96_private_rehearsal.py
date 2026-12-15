"""C8 fixture-only witnesses. No provider, live grant, routing or production entry point."""

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from app.services.social.vk_access import VKAccessSnapshot, VKSelection, decide_vk_access

METHODS = frozenset({"wall.get", "groups.getById", "users.get", "newsfeed.search"})
# This is an invented scope contract of the double, not VK documentation.
SCOPE = "fixture:vk-search-read"
READS = frozenset({"manual", "scheduled", "fetch", "result", "replay"})


class Hold(Exception):
    """No fallback or widening."""


def require(condition):
    if not condition:
        raise Hold


def encode(purpose, *payload):
    return json.dumps(
        ["C8/fake-vk/v1", purpose, *payload], sort_keys=True, allow_nan=False, separators=(",", ":"), default=str
    ).encode()


def digest(*payload):
    return sha256(encode("pin", *payload)).hexdigest()


@dataclass(frozen=True)
class Grant:
    """Independent provider-double attestation. Epoch alone is NOT evidence."""

    tenant: int
    principal: int
    credential: int
    epoch: UUID
    subject: int
    application: int
    expires: datetime
    methods: tuple[str, ...]
    scopes: tuple[str, ...]
    mapping: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Review:
    """All fields come from the observed fixture, never form parameters."""

    decision: UUID
    issued: datetime
    expires: datetime
    reviewer: int
    task: int
    version: int
    revision: int
    binding: str
    source: int
    schedule: int
    namespace: str
    alias: int
    first_due: datetime
    definition: str
    inventory: str
    grant: Grant

    @property
    def authority(self):
        return digest(asdict(self.grant))

    @property
    def evidence(self):
        return digest(asdict(self))


@dataclass(frozen=True)
class Signature:
    issuer: bytes
    reviewer: bytes


@dataclass(frozen=True)
class Keys:
    """Trust anchors pinned independently of fixture decisions and envelopes."""

    issuer: Ed25519PublicKey
    reviewer: Ed25519PublicKey
    operator: Ed25519PublicKey
    reviewer_id: int
    operator_id: int

    def _verify(self, key, signature, payload):
        try:
            key.verify(signature, payload)
        except InvalidSignature:
            raise Hold from None

    def read(self, observed: Review, signature: Signature, *, actor, now, phase, boundary):
        g = observed.grant
        ids = (
            actor,
            self.reviewer_id,
            self.operator_id,
            observed.task,
            observed.version,
            observed.revision,
            observed.source,
            observed.schedule,
            observed.alias,
            g.subject,
            g.application,
            g.credential,
            g.tenant,
        )
        require(all(type(n) is int and n > 0 for n in ids))
        require(len({key.public_bytes_raw() for key in (self.issuer, self.reviewer, self.operator)}) == 3)
        require(actor == g.principal == self.operator_id and self.reviewer_id == observed.reviewer != actor)
        require(observed.namespace == "agent" and observed.binding == "vk")
        require(isinstance(g.epoch, UUID) and isinstance(observed.decision, UUID))
        require(observed.issued <= now < observed.expires <= min(g.expires, observed.issued + timedelta(hours=1)))
        require((phase == "PREPARED" and boundary == "publish") or (phase == "CANDIDATE" and boundary in READS))
        self._verify(self.issuer, signature.issuer, encode("grant", asdict(g)))
        self._verify(self.reviewer, signature.reviewer, encode("consent", observed.evidence))
        require(g.mapping == tuple((method, SCOPE) for method in sorted(METHODS)))
        require(g.methods == tuple(sorted(METHODS)) and g.scopes == (SCOPE,))
        snapshot = VKAccessSnapshot(
            tenant_id=g.tenant,
            mode="user",
            credential_id=g.credential,
            owner_user_id=actor,
            expires_at=g.expires,
            allowed_methods=frozenset(g.methods),
            granted_scopes=frozenset(g.scopes),
            method_scopes={method: frozenset({scope}) for method, scope in g.mapping},
        )
        decision = decide_vk_access(
            VKSelection("user", g.credential),
            snapshot,
            tenant_id=g.tenant,
            active_member_ids=frozenset({actor}),
            required_methods=METHODS,
            now=now,
        )
        require(decision.allowed)
        return observed.source

    def handoff(self, observed, consent, *, actor, now, phase, cursor, receipt, signatures):
        forward = phase == "PREPARED"
        require(forward or phase == "CANDIDATE")
        self.read(observed, consent, actor=actor, now=now, phase=phase, boundary="publish" if forward else "result")
        if receipt is None:
            require(cursor == observed.first_due)
        else:
            require(not forward and observed.first_due <= now and observed.first_due < cursor)
        require(now < cursor)
        payload = movement(observed, phase, cursor, receipt)
        reviewer, operator = signatures
        self._verify(self.reviewer, reviewer, payload)
        self._verify(self.operator, operator, payload)
        return ("OLD_STOPPED", "CANDIDATE") if forward else ("REVERSED",)


def movement(review, phase, cursor, receipt):
    # Unique decision id, direction, prior state, exact occurrence and settlement.
    return encode("move", review.evidence, phase, cursor, receipt)


class Witnesses:
    """Three ephemeral identities per test. Only the verifier sees public keys."""

    def __init__(self, reviewer, operator):
        self.issuer = Ed25519PrivateKey.generate()
        self.reviewer = Ed25519PrivateKey.generate()
        self.operator = Ed25519PrivateKey.generate()
        self.keys = Keys(
            self.issuer.public_key(), self.reviewer.public_key(), self.operator.public_key(), reviewer, operator
        )

    def consent(self, review):
        return Signature(
            self.issuer.sign(encode("grant", asdict(review.grant))),
            self.reviewer.sign(encode("consent", review.evidence)),
        )

    def approve(self, review, phase, cursor, receipt=None):
        payload = movement(review, phase, cursor, receipt)
        return self.reviewer.sign(payload), self.operator.sign(payload)
