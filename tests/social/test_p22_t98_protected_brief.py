"""Source-only evidence for the protected Inbox decision format and disabled default."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.core.config import Settings, settings
from app.services.social import brief_writer
from app.services.social import protected_brief_handoff as protected

__source_only__ = True


def test_discriminator_cannot_authorize_the_old_checksum_and_binds_immutable_fields(monkeypatch):
    due = datetime(2026, 12, 16, 6, tzinfo=timezone.utc)
    alias = SimpleNamespace(tenant_id=11, id=49, name="Subject's signed alias", payload={"signed_config": "synthetic"})
    state = SimpleNamespace(
        user_id=77, settings_id=2, settings_revision=1, original_due_at=due, legacy_predecessor_job_id=3
    )
    proof = (9, "owner", 2, "config", 19)
    state.definition_hash = protected.definition(alias, state, proof)
    assert protected.bound(state.definition_hash)
    assert len(state.definition_hash) == 64
    assert not protected.bound(brief_writer._hash(alias))
    assert state.definition_hash != brief_writer._hash(alias)
    assert protected.valid_definition(alias, state, proof)
    good = state.definition_hash
    state.definition_hash = "p" + "ю" * 63
    assert not protected.valid_definition(alias, state, proof)
    state.definition_hash = good
    assert not protected.valid_definition(alias, state, (*proof[:-1], 20))
    state.settings_revision = 2
    assert not protected.valid_definition(alias, state, proof)
    state.settings_revision = 1
    alias.name = "Different definition"
    assert not protected.valid_definition(alias, state, proof)
    alias.name = "Subject's signed alias"
    monkeypatch.setattr(settings, "SECRET_KEY", "rotated-synthetic-signing-key-123456789")
    assert not protected.valid_definition(alias, state, proof)


def test_short_lived_confirmation_is_bound_to_scope_and_purpose(monkeypatch):
    stamp = protected._stamp("review", 11, 49, 77)
    token = protected._signer().dumps(stamp)
    protected._check_confirmation(token, stamp)
    with pytest.raises(protected.ProtectedBriefHeld):
        protected._check_confirmation(token, protected._stamp("review", 11, 49, 78))
    with pytest.raises(protected.ProtectedBriefHeld):
        protected._check_confirmation(token, protected._stamp("enrolled", 11, 49, 77))
    with pytest.raises(protected.ProtectedBriefHeld):
        protected._check_confirmation(token + "x", stamp)
    monkeypatch.setattr(protected, "MAX_CONFIRM_AGE", -1)
    with pytest.raises(protected.ProtectedBriefHeld):
        protected._check_confirmation(token, stamp)


async def test_protected_nomination_and_gate_are_off_by_default(monkeypatch):
    assert Settings.model_fields["BRIEF_PROTECTED_HANDOFF_ENABLED"].default is False
    monkeypatch.setattr(settings, "BRIEF_PROTECTED_HANDOFF_ENABLED", False)
    instant = datetime.now(timezone.utc)
    assert await protected.tick_settings(11, 49, instant, now=instant) is None
    with pytest.raises(protected.ProtectedBriefHeld):
        protected.enabled()


async def test_master_off_does_not_probe_storage_for_an_enable_or_a_non_boolean_stop(monkeypatch):
    from app.core.permissions import permission_scope
    from app.core.tenant_context import tenant_scope
    from app.services.social import native_morning_brief as native

    def no_session():
        pytest.fail("Only an explicit protected opt-out may reach storage while the master is off")

    monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", False)
    monkeypatch.setattr(native, "async_session_maker", no_session)
    with tenant_scope(11), permission_scope(SimpleNamespace(id=77, is_active=True)):
        for enabled, consent in ((True, True), (False, True), (0, False), (False, 0)):
            with pytest.raises(PermissionError, match="^native_brief_disabled$"):
                await native.save_settings(
                    user_id=77,
                    expected_revision=1,
                    enabled=enabled,
                    inbox_consent=consent,
                    local_time="09:00",
                    timezone_name="Europe/Kirov",
                    days=2,
                )
