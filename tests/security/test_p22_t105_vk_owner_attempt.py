"""Offline checks for the non-authorizing fixture's current policy pin."""

from copy import deepcopy

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.social import vk_owner_attempt as contract

__source_only__ = True


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(contract.settings, "VK_APP_ID", "42")
    monkeypatch.setattr(contract.settings, "VK_REDIRECT_URI", "https://example.invalid/oauth/complete")


def test_pin_is_stable_and_redacted():
    pin = contract.policy_pin()
    assert len(pin) == 64
    assert contract.policy_pin() == pin
    assert "example.invalid" not in pin


@pytest.mark.parametrize("app_id", ["", None, "0", " 42 ", "42,43", "۴۲"])
def test_absent_or_noncanonical_application_is_held(monkeypatch, app_id):
    monkeypatch.setattr(contract.settings, "VK_APP_ID", app_id)
    with pytest.raises(contract.AttemptHeld, match="owner_attempt_policy_unavailable"):
        contract.policy_pin()


def test_new_configured_application_does_not_reuse_the_old_pin(monkeypatch):
    pin = contract.policy_pin()
    monkeypatch.setattr(contract.settings, "VK_APP_ID", "43")
    assert contract.policy_pin() != pin


@pytest.mark.parametrize(
    ("field", "value"),
    [("api_version", "5.200"), ("oauth_token_url", "https://example.invalid/token"), ("auth_type", "manual")],
)
def test_current_policy_reflects_the_catalog_not_archival_metadata(monkeypatch, field, value):
    original = deepcopy(contract.catalog_platform_config("vk"))
    pin = contract.policy_pin()
    monkeypatch.setattr(contract, "catalog_platform_config", lambda key: {**original, field: value})
    if field == "auth_type":
        with pytest.raises(contract.AttemptHeld):
            contract.policy_pin()
    else:
        assert contract.policy_pin() != pin


@pytest.mark.asyncio
async def test_non_fixture_or_no_owned_transaction_is_held_before_sql():
    async with AsyncSession() as db:
        with pytest.raises(contract.AttemptHeld, match="owner_attempt_fixture_unavailable"):
            await contract.open_fixture_attempt(db)


@pytest.mark.asyncio
async def test_no_browser_success_flag_or_raw_receipt_enters_the_interface():
    async with AsyncSession() as db:
        with pytest.raises(contract.AttemptHeld, match="owner_attempt_unavailable"):
            await contract.finish_fixture_attempt(db, {"provider_confirmed": True})
