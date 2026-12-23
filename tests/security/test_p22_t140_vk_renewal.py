"""DB-exempt checks of the canonical renewal transaction boundary."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.social import vk_connections as conn
from app.services.social import vk_oauth
from app.services.social.vk_access import VKAccessSnapshot, VKSelection

__source_only__ = True
pytestmark = pytest.mark.asyncio


async def _decision():
    return await conn.check_canonical_read_access(
        VKSelection("user", 13), tenant_id=7, actor_id=11, required_methods=frozenset({"wall.get"})
    )


@pytest.mark.parametrize("case", ["success", "no_method", "preview", "dry", "replayed", "binding_changed"])
async def test_canonical_refresh_at_complete_authorization_boundary(monkeypatch, case):
    calls, writes = [], []
    in_transaction = fresh = False

    async def read(*args, **kwargs):
        snapshot = VKAccessSnapshot(
            tenant_id=7,
            mode="user",
            active=True,
            owner_user_id=11,
            credential_id=13,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1 if fresh else -1),
            granted_scopes=frozenset({"wall"}),
            allowed_methods=frozenset() if case == "no_method" else frozenset({"wall.get"}),
            method_scopes={"wall.get": frozenset({"wall"})},
        )
        return snapshot, SimpleNamespace(meta={"refresh_available": True}), frozenset({11})

    async def refresh(owner, pin):
        nonlocal fresh
        assert not in_transaction and (owner, pin) == (11, 13)
        calls.append(pin)
        fresh = True
        return True

    monkeypatch.setattr(conn, "_authorized_snapshot", read)
    monkeypatch.setattr(vk_oauth, "renew_pinned_access", refresh)

    async def transaction():
        nonlocal in_transaction
        in_transaction = True
        try:
            if case == "replayed":
                return "old receipt"
            decision = await _decision()
            if not decision.allowed:
                return decision.reason
            binding = (7, 11, 14 if (fresh and case == "binding_changed") else 13)
            conn.fence_run_vk_renewal(binding, will_execute=case != "dry")
            writes.append(binding)
            return "created"
        finally:
            in_transaction = False

    if case == "binding_changed":
        with pytest.raises(conn.VKConnectionDenied):
            await conn.with_run_vk_renewal(transaction)
    elif case == "preview":
        assert not (await _decision()).allowed
    else:
        result = await conn.with_run_vk_renewal(transaction)
        expected = {
            "success": "created",
            "no_method": "method_not_granted",
            "dry": "connection_expired",
            "replayed": "old receipt",
        }
        assert result == expected[case]
    assert calls == ([13] if case in {"success", "binding_changed"} else [])
    assert writes == ([(7, 11, 13)] if case == "success" else [])


async def test_nested_read_only_scope_suppresses_probe(monkeypatch):
    snapshot = VKAccessSnapshot(
        tenant_id=7,
        mode="user",
        active=True,
        credential_id=13,
        owner_user_id=11,
        expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    monkeypatch.setattr(conn, "_authorized_snapshot", AsyncMock(return_value=(snapshot, None, frozenset({11}))))
    refresh = AsyncMock()
    monkeypatch.setattr(vk_oauth, "renew_pinned_access", refresh)

    async def inspect():
        with conn.without_vk_renewal():
            return await _decision()

    assert not (await conn.with_run_vk_renewal(inspect)).allowed
    refresh.assert_not_awaited()
