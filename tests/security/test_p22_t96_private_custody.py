"""C9 independent keys, immutable evidence and dormant entry points, no I/O."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy.dialects.postgresql import dialect

from app.core.access_catalog import RESOURCES
from app.models.planner.execution_plan import VKCustodyReceipt
from app.services import private_vk_custody as custody
from app.services.private_vk_authority import METHODS, Approval, Hold, Policy, Review, Target, Witness, encode

__source_only__ = True


class Signers:
    """Disposable keys and invented scopes. No VK permission claim."""

    def __init__(self, tenant, actor, reviewer):
        self.issuer, self.operator, self.reviewer = [Ed25519PrivateKey.generate() for _ in range(3)]
        self.policy = Policy(
            self.issuer.public_key(),
            self.operator.public_key(),
            self.reviewer.public_key(),
            tenant,
            actor,
            reviewer,
            tuple((m, "mock:search") for m in sorted(METHODS)),
        )

    def consent(self, r):
        return Witness(
            r.decision,
            self.issuer.sign(r.success(self.policy)),
            self.reviewer.sign(encode("grant-revision", r.columns(self.policy)["evidence_sha256"])),
        )

    def movement(self, intent):
        payload = encode("once", intent)
        return Approval(self.operator.sign(payload), self.reviewer.sign(payload))


@pytest.fixture
def bound():
    now = datetime.now(timezone.utc)
    r = Review(
        Target(1, 2, 3, 1, "vk", 4, 5),
        uuid4(),
        6,
        now,
        now + timedelta(minutes=10),
        1,
        7,
        8,
        now + timedelta(minutes=5),
        "a" * 64,
        "b" * 64,
        uuid4(),
        90,
        63,
        now + timedelta(hours=1),
    )
    s = Signers(1, 2, 6)
    return s, r, s.consent(r)


def test_inactive_and_no_generic_resource():
    with pytest.raises(Hold):
        custody.reviewed_policy()
    assert not any(resource.table_name == VKCustodyReceipt.__tablename__ for resource in RESOURCES)
    assert VKCustodyReceipt.objects is None
    assert not VKCustodyReceipt.__table__.foreign_keys


@pytest.mark.parametrize("field", ["tenant", "principal", "task", "revision", "binding", "source", "credential"])
def test_other_target_refused(bound, field):
    s, r, w = bound
    value = "other" if field == "binding" else 100
    with pytest.raises(Hold):
        s.policy.verify(replace(r, target=replace(r.target, **{field: value})), w, r.issued)


@pytest.mark.parametrize(
    "field",
    [
        "decision",
        "version",
        "reviewer",
        "schedule",
        "alias",
        "first_due",
        "definition",
        "inventory",
        "epoch",
        "subject",
        "application",
        "grant_expiry",
    ],
)
def test_each_pin_must_survive(bound, field):
    s, r, w = bound
    value = getattr(r, field)
    changed = (
        value + timedelta(seconds=1)
        if isinstance(value, datetime)
        else (value + 1 if isinstance(value, int) else "c" * 64 if isinstance(value, str) else uuid4())
    )
    with pytest.raises(Hold):
        s.policy.verify(replace(r, **{field: changed}), w, r.issued)


def test_checked_success_not_just_epoch_or_account(bound):
    s, r, w = bound
    assert s.policy.verify(r, w, r.issued) == r.columns(s.policy)
    for time in (r.issued - timedelta(microseconds=1), r.expires):
        with pytest.raises(Hold):
            s.policy.verify(r, w, time)
    for bad in (replace(w, success=s.operator.sign(r.success(s.policy))), replace(w, consent=w.success)):
        with pytest.raises(Hold):
            s.policy.verify(r, bad, r.issued)
    for bad in (
        replace(s.policy, operator=s.policy.reviewer),
        replace(s.policy, reviewer_id=s.policy.operator_id),
        replace(s.policy, mapping=s.policy.mapping[:-1]),
        replace(s.policy, mapping=tuple((method, "other") for method in sorted(METHODS))),
    ):
        with pytest.raises(Hold):
            bad.verify(r, w, r.issued)


def test_both_signatures_bind_direction_and_settlement(bound):
    s, r, w = bound
    intent = custody._intent(r, r.columns(s.policy)["evidence_sha256"], "89", r.first_due, None, reverse=False)
    approvals = s.movement(intent)
    s.policy.movement(intent, approvals)
    with pytest.raises(Hold):
        s.policy.movement(intent, replace(approvals, reviewer=approvals.operator))
    for key, value in (
        ("reverse", True),
        ("cursor_at", r.expires),
        ("settlement", "a" * 64),
        ("consent_version", "90"),
    ):
        with pytest.raises(Hold):
            s.policy.movement({**intent, key: value}, approvals)


def test_downgrade_restores_exact_0176_source_lane_definition(monkeypatch):
    original = import_module("migrations.versions.0176_p22t96_private_lanes")
    custody_revision = import_module("migrations.versions.p22t96_private_custody")
    ops = [Mock(), Mock()]
    for migration, operation in zip((original, custody_revision), ops, strict=True):
        operation.get_bind.return_value = SimpleNamespace(dialect=dialect(), scalar=lambda _: False)
        monkeypatch.setattr(migration, "op", operation)
        monkeypatch.setattr(migration, "settings", SimpleNamespace(DB_SCHEMA="offline_restore"))
    monkeypatch.setattr(original, "_change_delete_action", Mock())
    monkeypatch.setattr(original, "inventory", lambda *_: {"ownerless": []})
    monkeypatch.setattr(original, "reviewed_private_ids", lambda *_: [])
    monkeypatch.setattr(original, "context", SimpleNamespace(get_x_argument=lambda **_: {}))

    original.upgrade()
    custody_revision.downgrade()

    def definition(operation):
        (statement,) = [
            call.args[0] for call in operation.execute.call_args_list if "CREATE OR REPLACE FUNCTION" in call.args[0]
        ]
        return statement

    # PostgreSQL stores the function body exactly as written, not dedented or
    # normalized. Also pin the declaration and language/return attributes.
    assert definition(ops[1]) == definition(ops[0])
