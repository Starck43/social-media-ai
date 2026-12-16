"""Offline guards for the isolated application custody operation."""

__source_only__ = True

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.models import DigestRun
from app.services.digest.checkpoints import new_checkpoint, transition
from app.services.digest.html_parts import SPLITTER_VERSION, split_digest_html
from app.services.digest.native_custody import _epoch, _isolated, _utc, _verify_settled_recipient

DUE = datetime(2026, 12, 14, 6, tzinfo=timezone.utc)


def test_epoch_binds_due_principal_consent_and_definition():
    binding = (11, 29, 37, 2, 1, 47, 5, "day", "Europe/Kirov", 7, "telegram", "synthetic", 63, 1, 89)
    expected = _epoch("fixture", DUE, binding)
    assert len(expected) == 32
    assert _epoch("fixture", DUE.astimezone(timezone(timedelta(hours=3))), binding) == expected
    assert _epoch("fixture", DUE + timedelta(days=1), binding) != expected
    for position, change in ((4, 2), (6, 8), (11, "another synthetic recipient"), (13, 2)):
        updated = (*binding[:position], change, *binding[position + 1 :])
        assert _epoch("fixture", DUE, updated) != expected
    with pytest.raises(ValueError, match="aware_time"):
        _utc(DUE.replace(tzinfo=None))


@pytest.mark.parametrize(
    "settings_override",
    [
        {"DB_SCHEMA": "public"},
        {"DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED": False},
        {"PERSONAL_BILLING_ENABLED": False},
        {"USER_SERVICE_PLANS_ENABLED": True},
    ],
)
async def test_unapproved_mode_fails_before_connection_probe(monkeypatch, settings_override):
    permitted = {
        "DB_SCHEMA": "t12_drill",
        "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED": True,
        "PERSONAL_BILLING_ENABLED": True,
        "USER_SERVICE_PLANS_ENABLED": False,
    }
    for key, value in (permitted | settings_override).items():
        monkeypatch.setattr(settings, key, value)
    db = AsyncMock()
    with pytest.raises(PermissionError, match="isolated_mode"):
        await _isolated(db)
    db.scalar.assert_not_awaited()


async def test_even_named_schema_requires_private_unix_transport(monkeypatch):
    for key, value in dict(
        DB_SCHEMA="t12_drill",
        DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED=True,
        PERSONAL_BILLING_ENABLED=True,
        USER_SERVICE_PLANS_ENABLED=False,
    ).items():
        monkeypatch.setattr(settings, key, value)
    db = AsyncMock()
    db.scalar.return_value = False
    with pytest.raises(PermissionError, match="private_socket"):
        await _isolated(db)
    assert "listen_addresses" in str(db.scalar.await_args.args[0])
    db.scalar.return_value = True
    await _isolated(db)


def _sent_run(*targets, generation="fixture-generation", settled=True):
    content = "Synthetic checkout summary"
    parts = split_digest_html(content)
    state = new_checkpoint(
        run_id=3,
        tenant_id=7,
        generation=generation,
        content=content,
        splitter=SPLITTER_VERSION,
        targets=[
            {"binding_id": binding, "channel": channel, "destination_id": destination, "parts": parts}
            for binding, channel, destination in targets
        ],
    )
    if settled:
        for target_index in range(len(targets)):
            for i in range(len(parts)):
                state = transition(state, target_index, i, "in_flight")
                state = transition(state, target_index, i, "sent", message_id="fixture-ack")
    return SimpleNamespace(content=content, delivery_state=state)


@pytest.mark.parametrize(
    ("raw_destination", "canonical_destination"),
    [("  @FixtureInbox  ", "@fixtureinbox"), (" FixtureBox ", "FixtureBox")],
)
async def test_reversal_reads_exact_locked_run_and_normalized_recipient(raw_destination, canonical_destination):
    sub = SimpleNamespace(tenant_id=7, period="day")
    batch = SimpleNamespace(
        status="sent", run_id=3, generation="fixture-generation", period_start=DUE.date(), period_end=DUE.date()
    )
    binding = SimpleNamespace(id=11, channel="telegram", chat_id=raw_destination)
    db = AsyncMock()
    db.scalar.return_value = _sent_run((11, "telegram", canonical_destination))
    await _verify_settled_recipient(db, sub, batch, binding)
    read = db.scalar.await_args.args[0]
    assert read.column_descriptions[0]["entity"] is DigestRun
    assert set(read.compile().params.values()) == {3, 7, "day", DUE.date(), "sent"}
    assert read._for_update_arg.read and read._for_update_arg.nowait
    assert read.get_execution_options()["populate_existing"]


@pytest.mark.parametrize(
    "targets",
    [
        ((12, "telegram", "FixtureBox"),),
        ((11, "max", "FixtureBox"),),
        ((11, "telegram", "fixturebox"),),
        ((11, "telegram", "FixtureBox"), (12, "max", "OtherFixture")),
    ],
)
async def test_settled_evidence_requires_exactly_the_original_recipient(targets):
    sub = SimpleNamespace(tenant_id=7, period="day")
    batch = SimpleNamespace(
        status="sent", run_id=3, generation="fixture-generation", period_start=DUE.date(), period_end=DUE.date()
    )
    binding = SimpleNamespace(id=11, channel="telegram", chat_id="FixtureBox")
    db = AsyncMock()
    db.scalar.return_value = _sent_run(*targets)
    with pytest.raises(PermissionError, match="checkpoint_recipient_mismatch"):
        await _verify_settled_recipient(db, sub, batch, binding)


async def test_missing_mismatched_or_unsettled_evidence_holds_and_empty_needs_no_run():
    sub = SimpleNamespace(tenant_id=7, period="day")
    batch = SimpleNamespace(
        status="sent", run_id=3, generation="fixture-generation", period_start=DUE.date(), period_end=DUE.date()
    )
    binding = SimpleNamespace(id=11, channel="telegram", chat_id="FixtureBox")
    db = AsyncMock()
    db.scalar.return_value = None
    with pytest.raises(PermissionError, match="missing_native_receipt"):
        await _verify_settled_recipient(db, sub, batch, binding)
    db.scalar.return_value = _sent_run((11, "telegram", "FixtureBox"), generation="another-generation")
    with pytest.raises(PermissionError, match="missing_native_receipt"):
        await _verify_settled_recipient(db, sub, batch, binding)
    db.scalar.return_value = _sent_run((11, "telegram", "FixtureBox"), settled=False)
    with pytest.raises(PermissionError, match="checkpoint_recipient_mismatch"):
        await _verify_settled_recipient(db, sub, batch, binding)
    db.scalar.reset_mock()
    empty = SimpleNamespace(status="skipped", analysis_ids=[], run_id=None, generation=None)
    await _verify_settled_recipient(db, sub, empty, binding)
    empty.run_id = 3
    with pytest.raises(PermissionError, match="missing_native_receipt"):
        await _verify_settled_recipient(db, sub, empty, binding)
    db.scalar.assert_not_awaited()
