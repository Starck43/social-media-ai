"""Focused regression tests for run finalization savepoint and stored-results VK access."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

__source_only__ = True


class _FakeNestedRollback(RuntimeError):
    pass


class _FakeNestedTx:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        self.session.nested_entered += 1
        return self

    async def __aexit__(self, exc_type, _exc, _tb):
        if exc_type is not None:
            self.session.nested_rolled_back += 1
        else:
            self.session.nested_committed += 1
        return False


class _FakeWorkerSession:
    def __init__(self, run):
        self.run = run
        self.nested_entered = 0
        self.nested_committed = 0
        self.nested_rolled_back = 0

    async def scalar(self, *_args, **_kwargs):
        return self.run

    def begin_nested(self):
        return _FakeNestedTx(self)


@pytest.mark.asyncio
async def test_project_job_status_isolates_compact_history_failure_in_savepoint(monkeypatch):
    from app.services import task_run_history, task_run_worker

    run = NS(
        id=19,
        task_id=1,
        status="running",
        checkpoint_encrypted="secret-checkpoint",
        result={"coverage": "partial"},
    )
    session = _FakeWorkerSession(run)

    async def _broken_compact(_session, _tenant_id, _task_id):
        raise RuntimeError('relation "public.digest_subscriptions" does not exist')

    monkeypatch.setattr(task_run_history, "compact_history", _broken_compact)

    await task_run_worker.project_job_status(session, 1, 19, 22329, "done")

    assert run.status == "done"
    assert run.checkpoint_encrypted is None
    assert session.nested_entered == 1
    assert session.nested_rolled_back == 1
    assert session.nested_committed == 0


def test_decide_vk_access_allow_expired_retains_active_owner_and_tenant_guards():
    from app.services.social.vk_access import VKAccessSnapshot, VKSelection, decide_vk_access

    selection = VKSelection("user", 27)
    expired_at = datetime.now(timezone.utc) - timedelta(hours=2)
    base = VKAccessSnapshot(
        tenant_id=1,
        mode="user",
        credential_id=27,
        owner_user_id=2,
        active=True,
        expires_at=expired_at,
        allowed_methods=frozenset({"wall.get"}),
        method_scopes={"wall.get": frozenset()},
    )

    # Normal execution still fails closed on expired token
    denied_normal = decide_vk_access(
        selection,
        base,
        tenant_id=1,
        active_member_ids=frozenset({2}),
        required_methods=frozenset({"wall.get"}),
    )
    assert denied_normal.allowed is False
    assert denied_normal.reason == "connection_expired"

    # Stored-result read allows expired active actor-owned token
    allowed_expired = decide_vk_access(
        selection,
        base,
        tenant_id=1,
        active_member_ids=frozenset({2}),
        required_methods=frozenset({"wall.get"}),
        allow_expired=True,
    )
    assert allowed_expired.allowed is True

    # Real authorization guards stay enforced even with allow_expired=True
    revoked = VKAccessSnapshot(**{**base.__dict__, "active": False})
    assert (
        decide_vk_access(
            selection,
            revoked,
            tenant_id=1,
            active_member_ids=frozenset({2}),
            required_methods=frozenset({"wall.get"}),
            allow_expired=True,
        ).reason
        == "connection_revoked"
    )
    wrong_owner = VKAccessSnapshot(**{**base.__dict__, "owner_user_id": 99})
    assert (
        decide_vk_access(
            selection,
            wrong_owner,
            tenant_id=1,
            active_member_ids=frozenset({2}),
            required_methods=frozenset({"wall.get"}),
            allow_expired=True,
        ).reason
        == "connection_owner_not_member"
    )
    wrong_cred = VKAccessSnapshot(**{**base.__dict__, "credential_id": 999})
    assert (
        decide_vk_access(
            selection,
            wrong_cred,
            tenant_id=1,
            active_member_ids=frozenset({2}),
            required_methods=frozenset({"wall.get"}),
            allow_expired=True,
        ).reason
        == "connection_selection_mismatch"
    )
    wrong_tenant = VKAccessSnapshot(**{**base.__dict__, "tenant_id": 2})
    assert (
        decide_vk_access(
            selection,
            wrong_tenant,
            tenant_id=1,
            active_member_ids=frozenset({2}),
            required_methods=frozenset({"wall.get"}),
            allow_expired=True,
        ).reason
        == "workspace_mismatch"
    )


@pytest.mark.asyncio
async def test_check_canonical_read_access_allow_expired_skips_http_renewal(monkeypatch):
    from app.services.social import vk_connections
    from app.services.social.vk_access import VKAccessSnapshot, VKSelection

    selection = VKSelection("user", 27)
    expired_snapshot = VKAccessSnapshot(
        tenant_id=1,
        mode="user",
        credential_id=27,
        owner_user_id=2,
        active=True,
        expires_at=datetime.now(timezone.utc) - timedelta(hours=3),
    )

    async def _fake_auth_snapshot(*_args, **_kwargs):
        return expired_snapshot, None, frozenset({2})

    renew_called = False

    async def _forbid_renew(*_args, **_kwargs):
        nonlocal renew_called
        renew_called = True
        raise AssertionError("_renew_expired_selection must not run when allow_expired=True")

    monkeypatch.setattr(vk_connections, "_authorized_snapshot", _fake_auth_snapshot)
    monkeypatch.setattr(vk_connections, "_renew_expired_selection", _forbid_renew)

    decision = await vk_connections.check_canonical_read_access(
        selection,
        tenant_id=1,
        actor_id=2,
        required_methods=frozenset({"wall.get"}),
        allow_expired=True,
    )
    assert decision.allowed is True
    assert renew_called is False


@pytest.mark.asyncio
async def test_run_allowed_sources_cache_distinguishes_credential_pins(monkeypatch):
    from app.core.pii import encrypt_pii
    from app.integrations.task_resources import ResolutionIssue
    from app.services.workspace import task_results_view as mod

    monkeypatch.setattr(mod, "_permits", lambda *_args, **_kwargs: True)

    async def _pin_aware_resolve(_session, _identity, _capability, selection):
        if getattr(selection.vk_access, "credential_id", None) == 27:
            return NS(resource_id=selection.resource_id)
        return ResolutionIssue.REAUTH

    monkeypatch.setattr(mod, "_resolve", _pin_aware_resolve)

    def _run_with_cred(run_id: int, cred_id: int):
        payload = {
            "plan": {
                "version": 1,
                "steps": [{"name": "collect", "operation": "social.collect", "bindings": ["src_10"]}],
                "bindings": [
                    {
                        "name": "src_10",
                        "capability": "vk.posts.read",
                        "resource_id": 10,
                        "credential_pin": {
                            "kind": "vk_credential",
                            "selection": {"mode": "user", "credential_id": cred_id},
                        },
                    }
                ],
            },
            "resources": [
                {
                    "capability_id": "vk.posts.read",
                    "selection": {
                        "kind": "social_source",
                        "resource_id": 10,
                        "credential_pin": {
                            "kind": "vk_credential",
                            "selection": {"mode": "user", "credential_id": cred_id},
                        },
                    },
                }
            ],
        }
        return NS(id=run_id, admitted_inputs_encrypted=encrypt_pii(json.dumps(payload)))

    cache = {}
    assert await mod._run_allowed_sources(None, _run_with_cred(1, 11), (1, 2, "owner"), cache) == set()
    assert await mod._run_allowed_sources(None, _run_with_cred(2, 27), (1, 2, "owner"), cache) == {10}
