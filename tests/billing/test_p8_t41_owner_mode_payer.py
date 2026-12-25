"""Owner-mode payer resolution when personal billing is disabled.

Source-only: real `app/services/billing/payer.py` over local doubles. No DB,
provider or personal account is touched.
"""

import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import ANY, AsyncMock

from sqlalchemy import Column, Integer

from tests.source_import_isolation import load_isolated_source

ROOT = Path(__file__).resolve().parents[2]


def _module(name, **attrs):
    module = ModuleType(name)
    module.__path__ = []
    module.__dict__.update(attrs)
    return module


class OwnerModePayerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = {
            "enabled": False,
            "actor": SimpleNamespace(id=7),
            "tenant": 3,
            "user": SimpleNamespace(id=7, is_active=True),
            "memberships": [SimpleNamespace(tenant_id=3)],
            "job_initiator": 7,
            "owner_memberships": [],
        }
        self.schedule_storage = AsyncMock()
        self.manager = SimpleNamespace(
            consent_task_payer=AsyncMock(return_value=SimpleNamespace(user_id=7)),
            resolve_task_payer=AsyncMock(return_value=SimpleNamespace(user_id=7)),
        )
        imports = {
            "app.core.config": _module("config", settings=SimpleNamespace(PERSONAL_BILLING_ENABLED=None)),
            "app.core.permissions": _module("permissions", get_current_user=lambda: self.state["actor"]),
            "app.core.tenant_context": _module("tenant_context", current_tenant_id=lambda: self.state["tenant"]),
            "app.core.database": _module("database", async_session_maker=self._session),
            "app.models": _module(
                "models",
                User=SimpleNamespace(
                    objects=SimpleNamespace(get=AsyncMock(side_effect=self._get_user)),
                ),
                Job=SimpleNamespace(
                    initiated_by_user_id=Column("initiated_by_user_id", Integer),
                    agent_task_id=Column("agent_task_id", Integer),
                    tenant_id=Column("tenant_id", Integer),
                    id=Column("id", Integer),
                ),
                PersonalBillingAccount=SimpleNamespace(objects=self.manager),
            ),
            "app.models.managers.personal_billing_manager": _module(
                "personal_billing_manager", require_payer_schedule=self.schedule_storage
            ),
            "app.models.managers.tenant_manager": _module(
                "tenant_manager",
                tenant_users=SimpleNamespace(
                    web_memberships=AsyncMock(side_effect=self._memberships),
                    web_memberships_for_tenant=AsyncMock(
                        side_effect=lambda _tenant_id: self.state["owner_memberships"]
                    ),
                ),
            ),
            "app.services.billing": _module("billing"),
        }
        imports["app.core.config"].settings.PERSONAL_BILLING_ENABLED = False
        self.payer = load_isolated_source("_p8_t41_owner_payer", ROOT / "app/services/billing/payer.py", imports)

    def _session(self):
        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def execute(self, statement):
                # The double keys off the query predicate, not a call count: a
                # statement that filters out NULL initiators sees the newest
                # non-NULL one, anything else sees the newest row's value.
                if "IS NOT NULL" in str(statement):
                    value = self.state.get("job_initiator_nonnull", self.state["job_initiator"])
                else:
                    value = self.state["job_initiator"]
                return SimpleNamespace(scalar_one_or_none=lambda: value)

        state = self.state
        session = Session()
        session.state = state
        return session

    async def _get_user(self, id, is_active):
        assert is_active is True
        if id == 7:
            return self.state["user"]
        if id == 9:
            # The manager filters is_active=True, so an inactive owner reads None.
            return SimpleNamespace(id=9, is_active=True) if self.state.get("owner_active", True) else None
        return None

    async def _memberships(self, user_id):
        return self.state["memberships"]

    def _set_enabled(self, value):
        self.payer.__isolated_imports__["app.core.config"].settings.PERSONAL_BILLING_ENABLED = value

    async def test_consent_uses_active_actor_without_a_personal_account(self):
        result = await self.payer.consent_current_user_as_task_payer(42)
        self.assertEqual(result.user_id, 7)
        self.assertEqual(result.payer_user_id, 7)
        self.assertEqual(result.agent_task_id, 42)
        self.manager.consent_task_payer.assert_not_awaited()
        self.schedule_storage.assert_awaited_once_with(ANY, 3, 42)

    async def test_consent_refuses_inactive_actor(self):
        self.state["actor"] = None
        with self.assertRaises(PermissionError):
            await self.payer.consent_current_user_as_task_payer(42)

    async def test_worker_resolves_job_initiator_without_stored_consent(self):
        result = await self.payer.resolve_scheduled_task_payer(task_id=42, tenant_id=3)
        self.assertEqual(result.user_id, 7)
        self.manager.resolve_task_payer.assert_not_awaited()
        self.schedule_storage.assert_awaited_once_with(ANY, 3, 42, explicit_worker=True)

    async def test_worker_resolves_manual_initiator_behind_a_scheduled_job(self):
        # Scheduled admission stores no initiator, so the newest job is NULL and
        # shadows the earlier manual run unless the query skips NULL rows.
        self.state["job_initiator"] = None
        self.state["job_initiator_nonnull"] = 7
        result = await self.payer.resolve_scheduled_task_payer(task_id=42, tenant_id=3)
        self.assertEqual(result.user_id, 7)
        self.assertEqual(result.payer_user_id, 7)
        self.manager.resolve_task_payer.assert_not_awaited()

    async def test_worker_refuses_when_job_has_no_trusted_initiator(self):
        self.state["job_initiator"] = None
        self.state["owner_memberships"] = []
        with self.assertRaises(PermissionError):
            await self.payer.resolve_scheduled_task_payer(task_id=42, tenant_id=3)

    async def test_workspace_owner_resolver_returns_primary_owner(self):
        self.state["owner_memberships"] = [
            SimpleNamespace(id=12, user_id=9, is_owner=True),
            SimpleNamespace(id=11, user_id=7, is_owner=True),
        ]
        result = await self.payer.resolve_scheduled_workspace_owner(tenant_id=3)
        # Earliest owner membership wins; user 7 is the active actor double.
        self.assertEqual(result.user_id, 7)
        self.assertEqual(result.payer_user_id, 7)

    async def test_workspace_owner_resolver_refuses_inactive_owner(self):
        self.state["owner_active"] = False
        self.state["owner_memberships"] = [SimpleNamespace(id=12, user_id=9, is_owner=True)]
        with self.assertRaises(PermissionError):
            await self.payer.resolve_scheduled_workspace_owner(tenant_id=3)

    async def test_workspace_owner_resolver_never_falls_back_in_personal_mode(self):
        self._set_enabled(True)
        self.state["owner_memberships"] = [SimpleNamespace(id=11, user_id=7, is_owner=True)]
        self.assertIsNone(await self.payer.resolve_scheduled_workspace_owner(tenant_id=3))

    async def test_stored_inactive_initiator_is_not_overridden_by_owner(self):
        # The shared scheduled-payer path keeps its fail-closed semantics:
        # an inactive stored initiator raises even when an owner exists.
        self.state["job_initiator"] = 9
        self.state["owner_active"] = False
        self.state["owner_memberships"] = [SimpleNamespace(id=11, user_id=7, is_owner=True)]
        with self.assertRaises(PermissionError):
            await self.payer.resolve_scheduled_task_payer(task_id=42, tenant_id=3)

    async def test_worker_refuses_revoked_membership(self):
        self.state["memberships"] = [SimpleNamespace(tenant_id=99)]
        with self.assertRaises(PermissionError):
            await self.payer.resolve_scheduled_task_payer(task_id=42, tenant_id=3)

    async def test_enabled_flag_still_uses_the_stored_payer(self):
        self._set_enabled(True)
        result = await self.payer.consent_current_user_as_task_payer(42)
        self.assertEqual(result.user_id, 7)
        self.manager.consent_task_payer.assert_awaited_once_with(42)
        self.manager.resolve_task_payer.assert_not_awaited()
        await self.payer.resolve_scheduled_task_payer(task_id=42, tenant_id=3)
        self.manager.resolve_task_payer.assert_awaited_once_with(task_id=42, tenant_id=3)
