"""Offline guards for the isolated application custody operation."""

__source_only__ = True

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.services.digest.native_custody import _epoch, _isolated, _utc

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
