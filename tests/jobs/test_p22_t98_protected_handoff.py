"""Fast checks for explicit confirmation; the durable paths use PostgreSQL."""

from datetime import datetime, timezone

import pytest

from app.core.config import settings
from app.services.digest import protected_handoff as handoff

DUE = datetime(2026, 12, 14, 6, tzinfo=timezone.utc)
SYNTHETIC_PROOF = (11, 7, 32, 5, 6, 8, 9, "day", "Europe/Kirov", 10, "telegram", "synthetic-test", 11, 1, 12)


def test_default_off_or_unsupported_plan_configuration_cannot_confirm(monkeypatch):
    monkeypatch.setattr(settings, "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED", True)
    monkeypatch.setattr(settings, "DIGEST_PROTECTED_HANDOFF_ENABLED", False)
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    with pytest.raises(PermissionError, match=handoff.HOLD):
        handoff._enabled()
    monkeypatch.setattr(settings, "DIGEST_PROTECTED_HANDOFF_ENABLED", True)
    handoff._enabled()
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", True)
    with pytest.raises(PermissionError, match=handoff.HOLD):
        handoff._enabled()


def test_confirmation_is_separate_from_id_and_invalidated_by_current_scope_or_alias_version():
    view = handoff._view(DUE, SYNTHETIC_PROOF, "100")
    sealed = handoff._signer().dumps(view)
    handoff._check_confirmation(sealed, view)
    for decision in ("7", sealed):
        other = handoff._view(DUE, SYNTHETIC_PROOF, "101")
        with pytest.raises(PermissionError, match=handoff.HOLD):
            handoff._check_confirmation(decision, other)
    for i, replacement in ((0, 12), (4, 8), (9, 41), (13, 2)):
        changed = list(SYNTHETIC_PROOF)
        changed[i] = replacement
        with pytest.raises(PermissionError, match=handoff.HOLD):
            handoff._check_confirmation(sealed, handoff._view(DUE, changed, "100"))
