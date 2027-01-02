"""Offline editor, admission and provider boundaries for selected Drive folders."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.core.config import settings
from app.core.pii import encrypt_pii
from app.integrations import task_resources as resources
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.catalog.task_capabilities import Direction
from app.integrations.google_drive import connection
from app.models import Tenant, WorkspaceConnection
from app.services import task_source_eligibility as eligibility
from app.services.execution_plan_contracts import parse_execution_plan
from app.web import task_editor

__source_only__ = True
pytestmark = pytest.mark.asyncio
IDENTITY = (7, 101, "owner")


@pytest.fixture
def slot(monkeypatch):
    for name in ("CREDENTIALS_KEY", "PII_ENCRYPTION_KEYS", "PII_INDEX_KEY"):
        monkeypatch.setattr(settings, name, Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "GOOGLE_DRIVE_CLIENT_ID", "task-fixture")
    monkeypatch.setattr(settings, "GOOGLE_DRIVE_CLIENT_SECRET", SecretStr("fixture"))
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://fixture.test")
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", False)
    for module in (resources, connection):
        monkeypatch.setattr(module, "_authorize", AsyncMock())
        monkeypatch.setattr(module, "provider_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(eligibility, "hidden_providers", AsyncMock(return_value=frozenset()))
    monkeypatch.setattr(task_editor, "_allowed", lambda *_: True)
    row = WorkspaceConnection(
        id=41,
        tenant_id=7,
        owner_user_id=101,
        provider_id="google_drive",
        platform="google_drive",
        account_key="my_drive",
        auth_method="oauth2",
        schema_version=CATALOG_VERSION,
        state="verified",
        is_active=True,
        label="Google Диск",
        config={
            "root_id": "home",
            "grant_revision": "a" * 32,
            "drive_scope": connection.SCOPE,
            "selected_folders": [
                {"id": "chosen", "name": "Reports", "access": "list"},
                {"id": "another", "name": "Reports", "access": "list"},
            ],
        },
    )
    tenant = SimpleNamespace(is_active=True, plan="business", plan_expires_at=None)

    class Session:
        async def execute(self, query):
            params = list(query.compile().params.values())
            assert params[2:] == ["google_drive", "oauth2", "my_drive"]
            return SimpleNamespace(scalar_one_or_none=lambda: row if params[:2] == [7, 101] else None)

        async def scalars(self, query):
            assert "workspace_connections" in str(query)
            return [row]

        async def scalar(self, query):
            assert "workspace_connection_secrets" in str(query)
            return row.id

        async def get(self, model, key, **kwargs):
            if model is WorkspaceConnection:
                assert key == row.id
                return row
            assert model is Tenant and key in (7, 8)
            return tenant

    return SimpleNamespace(session=Session(), row=row, tenant=tenant)


async def bind(slot):
    choices, limited = await eligibility.disk_choices(slot.session, IDENTITY)
    assert not limited and len(choices) == 2
    assert choices[0]["disk_key"] != choices[1]["disk_key"]
    assert all("Reports" in choice["disk_name"] for choice in choices)
    form = {"task_type": "documents", "disk_key": choices[0]["disk_key"], "disk_limit": "3"}
    plan, _ = await task_editor.editor_plan(slot.session, IDENTITY, form)
    return form, parse_execution_plan(json.dumps(plan))


async def test_editor_round_trip_is_selection_not_path_or_account_login(slot):
    form, plan = await bind(slot)
    (binding,) = plan.bindings
    assert (binding.capability, binding.resource_id, binding.path) == ("google_drive.folders.list", 41, "chosen")
    assert "my_drive" not in plan.model_dump_json() and "home" not in plan.model_dump_json()
    stored = SimpleNamespace(definition_encrypted=encrypt_pii(json.dumps({"plan": plan.model_dump(mode="json")})))
    reopened = task_editor._decode_editor_plan(stored)
    assert reopened["disk_key"] == form["disk_key"] and reopened["disk_limit"] == "3"
    assert (await task_editor.editor_plan(slot.session, IDENTITY, reopened))[0]["bindings"][0]["path"] == "chosen"


@pytest.mark.parametrize(
    "change",
    [
        "owner",
        "tenant",
        "visibility",
        "revoke",
        "downgrade",
        "expired",
        "revision",
        "account",
        "removed",
        "root",
        "sibling",
        "disabled",
    ],
)
async def test_stale_or_foreign_resource_is_not_authority(slot, change, monkeypatch):
    form, plan = await bind(slot)
    (binding,) = plan.bindings
    tenant_id, actor_id, _ = IDENTITY
    config = slot.row.config
    if change == "owner":
        actor_id += 1
    elif change == "tenant":
        tenant_id += 1
    elif change == "visibility":
        resources.provider_allowed.return_value = False
    elif change == "revoke":
        slot.row.is_active = False
    elif change == "downgrade":
        slot.tenant.plan = "starter"
    elif change == "expired":
        slot.tenant.plan_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    elif change == "revision":
        config["grant_revision"] = "b" * 32
    elif change == "account":
        config["root_id"] = "other"
    elif change == "removed":
        config["selected_folders"].pop(0)
    elif change in {"root", "sibling"}:
        binding = binding.model_copy(update={"path": "home" if change == "root" else "notChosen"})
    else:
        monkeypatch.setattr(settings, "GOOGLE_DRIVE_CLIENT_ID", "")
    result = await resources.resolve_task_resource(
        slot.session,
        tenant_id=tenant_id,
        actor_id=actor_id,
        capability_id=binding.capability,
        direction=Direction.READ,
        selection=binding.selection(),
        operation="disk.list_folder",
    )
    assert isinstance(result, resources.ResolutionIssue)
    if change not in {"root", "sibling"}:
        with pytest.raises(ValueError, match="disk_folder_required"):
            await task_editor.editor_plan(slot.session, (tenant_id, actor_id, "owner"), form)
