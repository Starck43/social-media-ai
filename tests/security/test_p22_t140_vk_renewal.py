"""DB-exempt checks of the canonical renewal transaction boundary."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.social import vk_connections as conn
from app.services.social import vk_oauth
from app.services.social.vk_access import VKAccessSnapshot, VKSelection
from tests.planner.test_p22_t41_task_pause_and_assignees_db import p22_t41_client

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
        return (
            snapshot,
            SimpleNamespace(meta={"refresh_available": True}, has_refresh_secret=True),
            frozenset({11}),
        )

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


@pytest.mark.parametrize("second", ["renewable", "missing_refresh", "denied_method", "stale_pending"])
async def test_recent_claim_does_not_hide_other_pin_denial(monkeypatch, second):
    # A recent owner-wide refresh on 13 is not authority to use/rotate 14.
    now = datetime.now(timezone.utc)
    recent = {"id": "peer", "state": "pending", "started_at": now.isoformat()}
    writes = []

    async def read(selection, **kwargs):
        pin = selection.credential_id
        expired = now - timedelta(hours=1)
        meta = {"refresh_available": True}
        if pin == 13:
            meta["refresh_attempt"] = recent
        elif second == "stale_pending":
            meta["refresh_attempt"] = {**recent, "started_at": (now - timedelta(minutes=3)).isoformat()}
        elif second == "missing_refresh":
            meta["refresh_available"] = False
        snapshot = VKAccessSnapshot(
            tenant_id=7,
            mode="user",
            active=True,
            owner_user_id=11,
            credential_id=pin,
            expires_at=expired,
            allowed_methods=frozenset() if pin == 14 and second == "denied_method" else frozenset({"wall.get"}),
        )
        return snapshot, SimpleNamespace(meta=meta, has_refresh_secret=True), frozenset({11})

    monkeypatch.setattr(conn, "_authorized_snapshot", read)
    refresh = AsyncMock()
    monkeypatch.setattr(vk_oauth, "renew_pinned_access", refresh)

    async def transaction():
        for pin in (13, 14):
            decision = await conn.check_canonical_read_access(
                VKSelection("user", pin), tenant_id=7, actor_id=11, required_methods=frozenset({"wall.get"})
            )
            if not decision.allowed:
                return decision.reason
        conn.fence_run_vk_renewal((7, 11, 13, 14))
        writes.append(True)

    if second == "renewable":
        with pytest.raises(conn.CanonicalVKRefreshPending):
            await conn.with_run_vk_renewal(transaction, wait_for_peer=False)
    else:
        assert await conn.with_run_vk_renewal(transaction, wait_for_peer=False) == (
            "method_not_granted" if second == "denied_method" else "connection_expired"
        )
    refresh.assert_not_awaited()
    assert not writes


async def test_peer_wait_is_bounded_and_leaves_exact_claim_untouched(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(conn.asyncio, "sleep", sleep)
    refresh = AsyncMock()
    monkeypatch.setattr(vk_oauth, "renew_pinned_access", refresh)
    probe = AsyncMock(side_effect=conn.CanonicalVKRefreshPending((7, 11, 13), {(7, 11, 13)}))
    with pytest.raises(conn.CanonicalVKRefreshPending):
        await conn.with_run_vk_renewal(probe)
    assert probe.await_count == 5
    assert [call.args for call in sleep.await_args_list] == [(0.25,), (0.5,), (1.0,), (2.0,)]
    refresh.assert_not_awaited()


async def test_manual_retryable_contention_is_typed_on_admin_web_api_and_agent(monkeypatch, p22_t41_client):
    from fastapi import HTTPException
    from starlette.datastructures import FormData

    from app.admin import work_task_ops
    from app.agent.toolset import work_tasks
    from app.api.v2 import tasks as api
    from app.core.tenant_context import tenant_scope
    from app.services import task_run_admission as admission
    from tests.admin.test_p22_t09_work_task_ops import _confirmation

    pending = AsyncMock(side_effect=conn.CanonicalVKRefreshPending((4, 3, 5), {(4, 7, 13)}))
    monkeypatch.setattr(admission, "with_run_vk_renewal", pending)

    with pytest.raises(admission.TaskRunAdmissionError, match=r"^vk_refresh_pending$") as conflict:
        await admission.task_run_service.admit_manual(3, expected_revision=5, request_key="service")
    assert conflict.value.code == "vk_refresh_pending"
    assert conflict.value.__suppress_context__

    view, req, fields = await _confirmation(monkeypatch)
    req.form = AsyncMock(return_value=FormData(fields))
    with tenant_scope(4):
        response = await view.run_submit(req)
    assert response.status_code == 303
    assert req.session["admin_message"] == {"type": "error", "message": "Запуск отклонён: vk_refresh_pending"}

    web = await p22_t41_client.post(
        "/web/tasks/3/run",
        data={"_csrf": "test-form-token", "expected_revision": "5", "request_key": "web"},
        headers={"Accept": "application/json"},
    )
    assert web.status_code == 409
    assert web.json() == {
        "ok": False,
        "code": "vk_refresh_pending",
        "title": "Запуск пока не начат",
        "hint": "Повторите запуск через несколько секунд.",
        "message": "",
        "task_url": "/web/tasks/3",
    }

    with pytest.raises(HTTPException) as error:
        await api.run_task(3, "api", expected_revision=5)
    assert error.value.status_code == 409 and error.value.detail == "vk_refresh_pending"
    assert await work_tasks.work_task_run(3, "agent", expected_revision=5) == {
        "error": "The run has not started. Try again in a few seconds.",
        "code": "vk_refresh_pending",
    }
    assert pending.await_count == 5


@pytest.mark.parametrize(
    ("meta", "has_refresh", "expected_allowed", "expected_reason"),
    [
        ({"refresh_available": True}, True, True, "local_policy_allowed"),
        ({"refresh_available": True, "refresh_attempt": {"state": "pending"}}, True, False, "connection_expired"),
        (
            {"refresh_available": True, "refresh_failed_at": datetime.now(timezone.utc).isoformat()},
            True,
            False,
            "connection_expired",
        ),
        ({"refresh_available": True}, False, False, "connection_expired"),
        ({}, True, False, "connection_expired"),
    ],
)
async def test_preview_renewable_vk_access_for_manage_tab_probe(
    monkeypatch, meta, has_refresh, expected_allowed, expected_reason
):
    from datetime import timedelta

    from app.services.social import vk_connections as vc
    from app.services.social.vk_access import VKAccessSnapshot, VKSelection

    snap = VKAccessSnapshot(
        tenant_id=1,
        mode="user",
        credential_id=27,
        owner_user_id=2,
        active=True,
        expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        granted_scopes=frozenset({"vkid.personal_info"}),
        allowed_methods=frozenset({"wall.get", "newsfeed.search"}),
    )
    row = SimpleNamespace(meta=meta, has_refresh_secret=has_refresh)

    async def _fake_snapshot(*_args, **_kwargs):
        return snap, row, {2}

    monkeypatch.setattr(vc, "_authorized_snapshot", _fake_snapshot)
    selection = VKSelection(mode="user", credential_id=27)

    # Without preview context, expired token remains denied.
    strict = await vc.check_canonical_read_access(
        selection, tenant_id=1, actor_id=2, required_methods=frozenset({"wall.get", "newsfeed.search"})
    )
    assert strict.allowed is False and strict.reason == "connection_expired"

    # Inside read-only preview context, only truly auto-renewable metadata passes.
    with vc.preview_renewable_vk_access():
        decision = await vc.check_canonical_read_access(
            selection, tenant_id=1, actor_id=2, required_methods=frozenset({"wall.get", "newsfeed.search"})
        )
    assert decision.allowed is expected_allowed
    assert decision.reason == expected_reason
