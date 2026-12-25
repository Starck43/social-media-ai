"""Owner-mode payer resolution when personal billing is disabled.

Source-only: real `app/services/billing/payer.py` over local doubles. No DB,
provider or personal account is touched.
"""

import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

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
            "owner_memberships": [],
        }
        self.schedule_refusal = Mock(side_effect=PermissionError("retired_schedule_reference"))
        self.manager = SimpleNamespace(
            consent_task_payer=AsyncMock(return_value=SimpleNamespace(user_id=7)),
            resolve_task_payer=AsyncMock(return_value=SimpleNamespace(user_id=7)),
        )
        imports = {
            "app.core.config": _module("config", settings=SimpleNamespace(PERSONAL_BILLING_ENABLED=None)),
            "app.core.permissions": _module("permissions", get_current_user=lambda: self.state["actor"]),
            "app.core.tenant_context": _module("tenant_context", current_tenant_id=lambda: self.state["tenant"]),
            "app.models": _module(
                "models",
                User=SimpleNamespace(
                    objects=SimpleNamespace(get=AsyncMock(side_effect=self._get_user)),
                ),
                PersonalBillingAccount=SimpleNamespace(objects=self.manager),
            ),
            "app.models.managers.personal_billing_manager": _module(
                "personal_billing_manager", refuse_retired_payer_schedule=self.schedule_refusal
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

    async def test_consent_refuses_retired_schedule_for_active_actor(self):
        with self.assertRaisesRegex(PermissionError, "retired_schedule_reference"):
            await self.payer.consent_current_user_as_task_payer(42)
        self.manager.consent_task_payer.assert_not_awaited()
        self.schedule_refusal.assert_called_once_with(3, 42)

    async def test_consent_refuses_inactive_actor(self):
        self.state["actor"] = None
        with self.assertRaises(PermissionError):
            await self.payer.consent_current_user_as_task_payer(42)
        self.schedule_refusal.assert_not_called()

    async def test_worker_cannot_fall_back_to_workspace_owner(self):
        # A retained job initiator or an active workspace owner cannot revive an AgentTask.
        self.state["owner_memberships"] = [SimpleNamespace(id=11, user_id=7, is_owner=True)]
        with self.assertRaisesRegex(PermissionError, "retired_schedule_reference"):
            await self.payer.resolve_scheduled_task_payer(task_id=42, tenant_id=3)
        self.schedule_refusal.assert_called_once_with(3, 42, explicit_worker=True)
        self.manager.resolve_task_payer.assert_not_awaited()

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

    async def test_enabled_flag_still_uses_the_stored_payer(self):
        self._set_enabled(True)
        result = await self.payer.consent_current_user_as_task_payer(42)
        self.assertEqual(result.user_id, 7)
        self.manager.consent_task_payer.assert_awaited_once_with(42)
        self.manager.resolve_task_payer.assert_not_awaited()
        await self.payer.resolve_scheduled_task_payer(task_id=42, tenant_id=3)
        self.manager.resolve_task_payer.assert_awaited_once_with(task_id=42, tenant_id=3)
