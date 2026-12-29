"""Unit tests for P22-T75 CRM runtime wiring (pins, resource resolution, crm.read, dry-run preview, visibility)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.pii import encrypt_pii
from app.integrations.bitrix24.client import Bitrix24Error
from app.integrations.bitrix24.crm_read import CrmReadError
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.catalog.task_capabilities import Direction, PinKind, ResourceKind
from app.integrations.task_resource_pins import WorkspaceAccountPin, WorkspaceConnectionPin
from app.integrations.task_resources import ResolutionIssue, ResourceSelection, ScopedResource, resolve_task_resource
from app.models.contacts.core import Contact, ContactIdentity
from app.services import task_run_crm
from app.services.contacts.identity import identity_index
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from app.services.task_execution_plans import _validate_resources
from app.services.task_run_operations import OPERATIONS as RUNTIME_OPERATIONS
from app.services.task_run_results import visible_artifacts
from app.services.task_run_worker import TaskStepUnavailable
from app.types import ActionType


def _make_conn(
    *,
    conn_id: int = 11,
    tenant_id: int = 1,
    owner_user_id: int = 7,
    provider_id: str = "bitrix24",
    state: str = "verified",
    is_active: bool = True,
    schema_version: int = CATALOG_VERSION,
    account_key: str = "portal.bitrix24.ru",
):
    return SimpleNamespace(
        id=conn_id,
        tenant_id=tenant_id,
        owner_user_id=owner_user_id,
        provider_id=provider_id,
        platform=provider_id,
        auth_method="oauth_token",
        state=state,
        is_active=is_active,
        schema_version=schema_version,
        account_key=account_key,
        config={},
    )


def _make_crm_resource(conn_id: int = 11, capability_id: str = "bitrix24.contacts.list") -> ScopedResource:
    conn = _make_conn(conn_id=conn_id, account_key=f"portal-{conn_id}.bitrix24.ru")
    pin = WorkspaceConnectionPin.from_connection(conn)
    return ScopedResource(
        tenant_id=1,
        actor_id=7,
        capability_id=capability_id,
        selection=ResourceSelection(ResourceKind.CRM, conn_id, credential_pin=pin),
    )


class _FakeSession:
    """Minimal async session double supporting scalar/get/add/flush without DB."""

    def __init__(self, *, conn=None, has_secret: bool = True, existing_identities=None, existing_contacts=None):
        self._conn = conn
        self._has_secret = has_secret
        self._existing_identities = list(existing_identities or [])
        self._existing_contacts = dict(existing_contacts or {})
        self.added: list[object] = []
        self._next_id = 100

    async def scalar(self, stmt):
        sql = str(stmt)
        if "workspace_connection_secrets" in sql:
            return 1 if self._has_secret else None
        if "workspace_connections" in sql:
            return self._conn
        if "contact_identities" in sql:
            params = stmt.compile().params
            vals = list(params.values())
            for ident in self._existing_identities:
                if (
                    ident.tenant_id in vals
                    and ident.connection_id in vals
                    and ident.kind in vals
                    and ident.blind_index in vals
                ):
                    return ident
            for obj in self.added:
                if isinstance(obj, ContactIdentity):
                    if (
                        obj.tenant_id in vals
                        and obj.connection_id in vals
                        and obj.kind in vals
                        and obj.blind_index in vals
                    ):
                        return obj
            return None
        return None

    async def get(self, model, pk):
        if model is Contact:
            return self._existing_contacts.get(pk)
        return None

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                self._next_id += 1
                obj.id = self._next_id


def _crm_step(params: dict, *, on_failure: str = "stop", name: str = "crm_read"):
    return SimpleNamespace(
        name=name,
        operation="crm.read",
        parameters=params,
        on_failure=on_failure,
        bindings=("crm",),
        inputs={},
    )


def _crm_context(*, tenant_id: int = 1, principal_id: int = 7, plan_dry_run: bool = False):
    return SimpleNamespace(
        run_id=55,
        tenant_id=tenant_id,
        principal_id=principal_id,
        payer_user_id=principal_id,
        plan=SimpleNamespace(dry_run=plan_dry_run),
    )


@pytest.mark.asyncio
async def test_resolve_task_resource_crm_verified_and_failures(monkeypatch):
    conn = _make_conn()
    pin = WorkspaceConnectionPin.from_connection(conn)
    session = _FakeSession(conn=conn, has_secret=True)

    monkeypatch.setattr("app.integrations.task_resources._authorize", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "app.integrations.task_resources._connection",
        AsyncMock(side_effect=lambda sess, _tid, _aid, _rid: sess._conn),
    )

    resolved = await resolve_task_resource(
        session,
        tenant_id=1,
        actor_id=7,
        capability_id="bitrix24.contacts.list",
        direction=Direction.READ,
        selection=ResourceSelection(ResourceKind.CRM, 11, credential_pin=pin),
    )
    assert isinstance(resolved, ScopedResource)
    assert resolved.capability_id == "bitrix24.contacts.list"
    assert resolved.selection.kind is ResourceKind.CRM
    assert resolved.selection.resource_id == 11
    assert resolved.selection.credential_pin == pin

    # Non-empty path rejected for CRM connections.
    with_path = await resolve_task_resource(
        session,
        tenant_id=1,
        actor_id=7,
        capability_id="bitrix24.contacts.list",
        direction=Direction.READ,
        selection=ResourceSelection(ResourceKind.CRM, 11, "/deals", credential_pin=pin),
    )
    assert with_path is ResolutionIssue.SELECT_RESOURCE

    # Wrong pin kind (account pin instead of connection pin) fails closed.
    wrong_pin = WorkspaceAccountPin.from_connection(conn)
    bad_pin = await resolve_task_resource(
        session,
        tenant_id=1,
        actor_id=7,
        capability_id="bitrix24.contacts.list",
        direction=Direction.READ,
        selection=ResourceSelection(ResourceKind.CRM, 11, credential_pin=wrong_pin),
    )
    assert bad_pin is ResolutionIssue.SELECT_RESOURCE

    # Rotated account_key invalidates pin digest.
    stale_pin = WorkspaceConnectionPin.from_connection(_make_conn(account_key="other.bitrix24.ru"))
    stale_res = await resolve_task_resource(
        session,
        tenant_id=1,
        actor_id=7,
        capability_id="bitrix24.contacts.list",
        direction=Direction.READ,
        selection=ResourceSelection(ResourceKind.CRM, 11, credential_pin=stale_pin),
    )
    assert stale_res is ResolutionIssue.REAUTH

    # Missing secret -> REAUTH; inactive connection -> UNAVAILABLE.
    no_secret = await resolve_task_resource(
        _FakeSession(conn=conn, has_secret=False),
        tenant_id=1,
        actor_id=7,
        capability_id="bitrix24.contacts.list",
        direction=Direction.READ,
        selection=ResourceSelection(ResourceKind.CRM, 11, credential_pin=pin),
    )
    assert no_secret is ResolutionIssue.REAUTH

    inactive = await resolve_task_resource(
        _FakeSession(conn=_make_conn(is_active=False), has_secret=True),
        tenant_id=1,
        actor_id=7,
        capability_id="bitrix24.contacts.list",
        direction=Direction.READ,
        selection=ResourceSelection(ResourceKind.CRM, 11, credential_pin=pin),
    )
    assert inactive is ResolutionIssue.UNAVAILABLE

    # Write direction is rejected for read-only bitrix24.* capabilities.
    write_attempt = await resolve_task_resource(
        session,
        tenant_id=1,
        actor_id=7,
        capability_id="bitrix24.contacts.list",
        direction=Direction.WRITE,
        selection=ResourceSelection(ResourceKind.CRM, 11, credential_pin=pin),
    )
    assert write_attempt is ResolutionIssue.READ_ONLY


@pytest.mark.asyncio
async def test_build_crm_reader_fail_closed_and_evidence_labels(monkeypatch):
    monkeypatch.delenv("CRM_READ_RELEASED", raising=False)
    monkeypatch.delenv("CRM_READ_FIXTURE_ONLY", raising=False)
    calls: list[tuple] = []

    async def fake_call(*args, **kwargs):
        calls.append((args, kwargs))
        return {"result": [{"ID": "1", "DATE_MODIFY": "2026-04-01T10:00:00+00:00"}]}

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)

    with pytest.raises(CrmReadError) as exc:
        await task_run_crm._build_crm_reader().read(
            "contacts.list", tenant_id=1, actor_id=7, connection_id=11, session=_FakeSession()
        )
    assert exc.value.code == "crm_read_not_released"
    assert calls == []

    # Fixture flag overrides live=True so fixture evidence can never masquerade as live.
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")
    page_fixture = await task_run_crm._build_crm_reader().read(
        "contacts.list", tenant_id=1, actor_id=7, connection_id=11, session=_FakeSession()
    )
    assert page_fixture.evidence == "fixture"
    assert len(calls) == 1

    # Deployment release without fixture flag produces live evidence.
    monkeypatch.delenv("CRM_READ_FIXTURE_ONLY", raising=False)
    page_live = await task_run_crm._build_crm_reader().read(
        "contacts.list", tenant_id=1, actor_id=7, connection_id=11, session=_FakeSession()
    )
    assert page_live.evidence == "live"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_read_crm_dry_run_previews_dedup_without_db_writes_or_pii_leak(monkeypatch):
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")

    existing_email_bidx = identity_index("email", "alice@example.invalid")
    existing_ident = SimpleNamespace(
        tenant_id=1,
        connection_id=11,
        contact_id=501,
        kind="email",
        blind_index=existing_email_bidx,
    )
    session = _FakeSession(existing_identities=[existing_ident])

    pages = [
        {
            "result": [
                {
                    "ID": "10",
                    "NAME": "Alice",
                    "LAST_NAME": "Existing",
                    "EMAIL": [{"VALUE": "alice@example.invalid"}],
                    "DATE_MODIFY": "2026-04-01T10:00:00+00:00",
                },
                {
                    "ID": "11",
                    "NAME": "Bob",
                    "LAST_NAME": "New",
                    "EMAIL": [{"VALUE": "bob@example.invalid"}],
                    "DATE_MODIFY": "2026-04-01T10:05:00+00:00",
                },
            ],
            "next": 2,
        },
        {
            "result": [
                {
                    "ID": "12",
                    "NAME": "Bob Duplicate",
                    "EMAIL": [{"VALUE": "BOB@example.invalid"}],
                    "DATE_MODIFY": "2026-04-01T10:10:00+00:00",
                }
            ]
        },
    ]
    call_idx = 0

    async def fake_call(*, tenant_id, actor_id, connection_id, method_name, params=None, session=None):
        nonlocal call_idx
        assert method_name == "crm.contact.list"
        assert connection_id == 11
        payload = pages[call_idx]
        call_idx += 1
        return payload

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)

    step = _crm_step(
        {
            "connection": 11,
            "entity_kind": "contact",
            "destination": "contact_core",
            "dedup_key": "email",
            "dry_run": True,
            "max_items": 50,
        }
    )
    out = await task_run_crm.read_crm(session, _crm_context(), step, {}, (_make_crm_resource(11),))

    assert session.added == []
    assert out.count == 3
    summary = out.references[0]
    conn_res = out.references[1]
    assert summary["kind"] == "crm_summary"
    assert summary["dry_run"] is True
    assert summary["evidence"] == "fixture"
    assert summary["would_create"] == 1
    assert summary["would_update"] == 1
    assert summary["duplicates"] == 2
    assert summary["written"] == 0
    assert conn_res["pages"] == 2
    assert conn_res["truncated"] is False
    assert conn_res["watermark"] == "2026-04-01T10:10:00+00:00"

    # Zero plaintext PII leaked into references or coverage.
    serialized = json.dumps({"refs": out.references, "cov": out.coverage})
    assert "alice@example.invalid" not in serialized
    assert "bob@example.invalid" not in serialized
    assert "Alice" not in serialized
    assert "Bob" not in serialized


@pytest.mark.asyncio
async def test_read_crm_live_import_writes_contacts_and_respects_field_mapping(monkeypatch):
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.delenv("CRM_READ_FIXTURE_ONLY", raising=False)

    session = _FakeSession()

    async def fake_call(*, tenant_id, actor_id, connection_id, method_name, params=None, session=None):
        return {
            "result": [
                {
                    "ID": "42",
                    "NAME": "Maria",
                    "EMAIL": [{"VALUE": "maria@example.invalid"}],
                    "PHONE": [{"VALUE": "+79990001122"}],
                    "DATE_MODIFY": "2026-04-02T12:00:00+00:00",
                }
            ]
        }

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)

    step = _crm_step(
        {
            "connection": 11,
            "entity_kind": "contact",
            "destination": "contact_core",
            "dedup_key": "email",
            "dry_run": False,
            "field_mapping": {"display_name": "NAME", "email": "EMAIL"},
            "max_items": 10,
        }
    )
    out = await task_run_crm.read_crm(session, _crm_context(), step, {}, (_make_crm_resource(11),))

    summary = out.references[0]
    assert summary["dry_run"] is False
    assert summary["evidence"] == "live"
    assert summary["created"] == 1
    assert summary["written"] == 1
    contacts = [o for o in session.added if isinstance(o, Contact)]
    idents = [o for o in session.added if isinstance(o, ContactIdentity)]
    assert len(contacts) == 1
    assert contacts[0].display_name_encrypted == "Maria"
    assert {i.kind for i in idents} == {"bitrix24_contact", "email"}
    assert all(i.connection_id == 11 for i in idents)


@pytest.mark.asyncio
async def test_read_crm_plan_dry_run_overrides_step_and_truncation_clears_watermark(monkeypatch):
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")
    session = _FakeSession()

    async def fake_call(*, tenant_id, actor_id, connection_id, method_name, params=None, session=None):
        return {
            "result": [
                {"ID": "1", "NAME": "One", "DATE_MODIFY": "2026-04-02T10:00:00+00:00"},
                {"ID": "2", "NAME": "Two", "DATE_MODIFY": "2026-04-02T11:00:00+00:00"},
                {"ID": "3", "NAME": "Three", "DATE_MODIFY": "2026-04-02T12:00:00+00:00"},
            ],
            "next": 3,
        }

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)
    step = _crm_step(
        {
            "connection": 11,
            "entity_kind": "contact",
            "destination": "contact_core",
            "dry_run": False,
            "max_items": 2,
        }
    )
    out = await task_run_crm.read_crm(session, _crm_context(plan_dry_run=True), step, {}, (_make_crm_resource(11),))
    assert session.added == []
    assert out.count == 2
    assert out.references[0]["dry_run"] is True
    assert out.references[0]["written"] == 0
    assert out.references[1]["truncated"] is True
    assert out.references[1]["watermark"] is None


@pytest.mark.asyncio
async def test_read_crm_multi_connection_distinct_ids_and_continue_partial(monkeypatch):
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")
    session = _FakeSession()

    async def fake_call(*, tenant_id, actor_id, connection_id, method_name, params=None, session=None):
        if connection_id == 12:
            raise Bitrix24Error("rate_limited", "Too many requests", status_code=429)
        return {"result": [{"ID": "10", "NAME": "Portal One", "DATE_MODIFY": "2026-04-02T09:00:00+00:00"}]}

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)
    res_pair = (_make_crm_resource(11), _make_crm_resource(12))
    params = {"connection": 11, "entity_kind": "contact", "destination": "contact_core", "dry_run": True}

    with pytest.raises(TaskStepUnavailable) as stop_exc:
        await task_run_crm.read_crm(session, _crm_context(), _crm_step(params, on_failure="stop"), {}, res_pair)
    assert str(stop_exc.value) == "request_budget_exhausted"

    partial = await task_run_crm.read_crm(
        session, _crm_context(), _crm_step(params, on_failure="continue_partial"), {}, res_pair
    )
    assert partial.count == 1
    by_conn = {r["connection_id"]: r for r in partial.references[1:]}
    assert by_conn[11]["status"] == "done"
    assert by_conn[12]["status"] == "unavailable"
    assert by_conn[12]["error"] == "request_budget_exhausted"


@pytest.mark.asyncio
async def test_read_crm_two_connections_same_external_id_stay_distinct(monkeypatch):
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")
    session = _FakeSession()

    async def fake_call(*, tenant_id, actor_id, connection_id, method_name, params=None, session=None):
        return {
            "result": [
                {
                    "ID": "10",
                    "NAME": f"Contact on {connection_id}",
                    "DATE_MODIFY": "2026-04-02T09:00:00+00:00",
                }
            ]
        }

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)
    step = _crm_step({"connection": 11, "entity_kind": "contact", "destination": "contact_core", "dry_run": False})
    out = await task_run_crm.read_crm(
        session, _crm_context(), step, {}, (_make_crm_resource(11), _make_crm_resource(12))
    )
    assert out.references[0]["created"] == 2
    contacts = [o for o in session.added if isinstance(o, Contact)]
    idents = [o for o in session.added if isinstance(o, ContactIdentity)]
    assert len(contacts) == 2
    assert {i.connection_id for i in idents} == {11, 12}


@pytest.mark.asyncio
async def test_visible_crm_results_filters_revoked_connections_and_hides_empty_summary(monkeypatch):
    pin11 = WorkspaceConnectionPin.from_connection(_make_conn(conn_id=11, account_key="a.bitrix24.ru"))
    pin12 = WorkspaceConnectionPin.from_connection(_make_conn(conn_id=12, account_key="b.bitrix24.ru"))
    snapshot = {
        "plan": {
            "version": 1,
            "dry_run": False,
            "bindings": [
                {
                    "name": "crm",
                    "capability": "bitrix24.contacts.list",
                    "resource_id": 11,
                    "credential_pin": {"kind": PinKind.CONNECTION.value, "digest": pin11.digest},
                },
                {
                    "name": "crm_2",
                    "capability": "bitrix24.contacts.list",
                    "resource_id": 12,
                    "credential_pin": {"kind": PinKind.CONNECTION.value, "digest": pin12.digest},
                },
            ],
            "steps": [
                {
                    "name": "crm_read",
                    "operation": "crm.read",
                    "bindings": ["crm", "crm_2"],
                    "parameters": {
                        "connection": 11,
                        "entity_kind": "contact",
                        "destination": "contact_core",
                        "dry_run": True,
                    },
                }
            ],
        },
        "resources": [
            {
                "capability_id": "bitrix24.contacts.list",
                "selection": {
                    "kind": "crm",
                    "resource_id": 11,
                    "credential_pin": {"kind": PinKind.CONNECTION.value, "digest": pin11.digest},
                },
            },
            {
                "capability_id": "bitrix24.contacts.list",
                "selection": {
                    "kind": "crm",
                    "resource_id": 12,
                    "credential_pin": {"kind": PinKind.CONNECTION.value, "digest": pin12.digest},
                },
            },
        ],
    }
    run = SimpleNamespace(
        tenant_id=1,
        admitted_inputs_encrypted=encrypt_pii(json.dumps(snapshot)),
        result={
            "artifacts": {
                "crm_read": [
                    {
                        "kind": "crm_summary",
                        "entity_kind": "contact",
                        "total_read": 5,
                        "would_create": 5,
                        "would_update": 0,
                        "created": 0,
                        "updated": 0,
                        "written": 0,
                        "duplicates": 0,
                        "skipped": 0,
                        "connection_ids": [11, 12],
                    },
                    {
                        "kind": "crm_connection_result",
                        "connection_id": 11,
                        "count": 2,
                        "would_create": 2,
                    },
                    {
                        "kind": "crm_connection_result",
                        "connection_id": 12,
                        "count": 3,
                        "would_create": 3,
                    },
                ]
            }
        },
    )

    async def fake_resolve(_session, *, selection, **_kwargs):
        if selection.resource_id == 11:
            return _make_crm_resource(11)
        return ResolutionIssue.REAUTH

    monkeypatch.setattr(task_run_crm, "resolve_task_resource", fake_resolve)

    def allow_source_view(identity, resource, action):
        return resource == "source" and action == ActionType.VIEW

    monkeypatch.setattr("app.services.task_execution_plans._permits", allow_source_view)
    monkeypatch.setattr("app.services.task_run_results._permits", allow_source_view)
    visible = await task_run_crm.visible_crm_results(_FakeSession(), run, (1, 7, "owner"))
    assert [c["connection_id"] for c in visible["connections"]] == [11]
    assert visible["summary"]["total_read"] == 2
    assert visible["summary"]["would_create"] == 2
    assert visible["summary"]["connection_ids"] == [11]

    monkeypatch.setattr(
        task_run_crm,
        "resolve_task_resource",
        AsyncMock(return_value=ResolutionIssue.REAUTH),
    )
    none_visible = await task_run_crm.visible_crm_results(_FakeSession(), run, (1, 7, "owner"))
    assert none_visible == {"summary": None, "connections": []}

    assert await visible_artifacts(_FakeSession(), run, (1, 7, "owner")) == []


@pytest.mark.asyncio
async def test_validate_resources_checks_crm_binding_match_entity_and_contact_permission(monkeypatch):
    conn = _make_conn(conn_id=11)
    session = _FakeSession(conn=conn)
    pin = WorkspaceConnectionPin.from_connection(conn)
    pin_payload = {"kind": PinKind.CONNECTION.value, "digest": pin.digest}

    def _plan(
        *,
        param_conn: int = 11,
        capability: str = "bitrix24.contacts.list",
        entity_kind: str = "contact",
        destination: str = "contact_core",
        dry_run: bool = True,
    ):
        return parse_execution_plan(
            json.dumps(
                {
                    "version": 1,
                    "dry_run": False,
                    "bindings": [
                        {
                            "name": "crm",
                            "capability": capability,
                            "resource_id": 11,
                            "credential_pin": pin_payload,
                        }
                    ],
                    "steps": [
                        {
                            "name": "crm_read",
                            "operation": "crm.read",
                            "bindings": ["crm"],
                            "parameters": {
                                "connection": param_conn,
                                "entity_kind": entity_kind,
                                "destination": destination,
                                "dry_run": dry_run,
                            },
                        }
                    ],
                }
            )
        )

    monkeypatch.setattr("app.services.task_execution_plans._permits", lambda _id, _res, _act: True)
    authorize = AsyncMock(return_value=None)
    connection = AsyncMock(return_value=conn)
    monkeypatch.setattr("app.integrations.task_resources._authorize", authorize)
    monkeypatch.setattr("app.integrations.task_resources._connection", connection)

    # Admission requires a released CRM reader even for a dry run.
    monkeypatch.setenv("CRM_READ_RELEASED", "0")
    with pytest.raises(ExecutionPlanError, match="^resource_unavailable$"):
        await _validate_resources(session, (1, 7, "owner"), _plan())
    connection.assert_not_awaited()

    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    (resource,) = await _validate_resources(session, (1, 7, "owner"), _plan())
    assert resource.selection.credential_pin == pin
    authorize.assert_awaited_once_with(session, 1, 7, require_source_view=True)
    connection.assert_awaited_once_with(session, 1, 7, 11)

    with pytest.raises(ExecutionPlanError, match="invalid_step_parameters"):
        await _validate_resources(session, (1, 7, "owner"), _plan(param_conn=99))

    with pytest.raises(ExecutionPlanError, match="invalid_step_parameters"):
        await _validate_resources(
            session, (1, 7, "owner"), _plan(capability="bitrix24.deals.list", entity_kind="contact")
        )

    monkeypatch.setattr(
        "app.services.task_execution_plans._permits",
        lambda _id, res, act: not (res == "contact" and act == ActionType.CREATE),
    )
    await _validate_resources(session, (1, 7, "owner"), _plan(dry_run=True))
    with pytest.raises(ExecutionPlanError, match="sink_unavailable"):
        await _validate_resources(session, (1, 7, "owner"), _plan(dry_run=False))


def test_runtime_operations_registers_crm_read():
    assert "crm.read" in RUNTIME_OPERATIONS


class _ListSession(_FakeSession):
    def __init__(self, *, connections=None, scenario=None):
        super().__init__()
        self._connections = list(connections or [])
        self._scenario = scenario

    async def scalars(self, _stmt):
        return list(self._connections)

    async def scalar(self, stmt):
        sql = str(stmt)
        if "agent_scenarios" in sql:
            return self._scenario
        return await super().scalar(stmt)


def test_crm_contacts_template_preset_expands_without_stored_connection():
    from app.services.ai.scenario_templates import TEMPLATES, expand_template

    assert "crm_contacts_to_core" in TEMPLATES
    draft = expand_template("crm_contacts_to_core")
    assert draft.task_type == "crm"
    crm_scope = draft.scope["crm"]
    assert crm_scope["entity_kind"] == "contact"
    assert crm_scope["dedup_key"] == "email"
    assert crm_scope["destination"] == "contact_core"
    assert crm_scope["dry_run"] is True
    assert "connection" not in crm_scope


@pytest.mark.asyncio
async def test_crm_plan_connector_gated_template_instantiation_and_decode_roundtrip():
    from app.services.ai.scenario_templates import expand_template
    from app.web import task_editor

    # Fail closed when no verified CRM connection exists.
    with pytest.raises(ExecutionPlanError, match="crm_connector_required"):
        await task_editor.crm_plan(_ListSession(connections=[]), (1, 7, "owner"), {"task_type": "crm"})

    conn1 = _make_conn(conn_id=11, account_key="portal1.bitrix24.ru")
    conn1.label = "Bitrix Main"
    conn2 = _make_conn(conn_id=12, account_key="portal2.bitrix24.ru")
    conn2.label = "Bitrix Branch"
    draft = expand_template("crm_contacts_to_core")
    scenario = SimpleNamespace(
        id=42,
        tenant_id=1,
        task_type=draft.task_type,
        is_active=True,
        scope=draft.scope,
    )

    # Instantiating from copied template injects chosen connection and preserves dry_run=True default.
    plan_payload, labels = await task_editor.editor_plan(
        _ListSession(connections=[conn1], scenario=scenario),
        (1, 7, "owner"),
        {"task_type": "crm", "crm_scenario_id": "42"},
    )
    assert labels == [{"name": "Bitrix Main"}]
    assert len(plan_payload["bindings"]) == 1
    assert plan_payload["bindings"][0]["capability"] == "bitrix24.contacts.list"
    assert plan_payload["bindings"][0]["resource_id"] == 11
    step = plan_payload["steps"][0]
    assert step["operation"] == "crm.read"
    assert step["scenario_id"] == 42
    assert step["parameters"]["connection"] == 11
    assert step["parameters"]["entity_kind"] == "contact"
    assert step["parameters"]["dedup_key"] == "email"
    assert step["parameters"]["destination"] == "contact_core"
    assert step["parameters"]["dry_run"] is True

    # Round-trip through parse_execution_plan and _decode_editor_plan.
    parsed = parse_execution_plan(json.dumps(plan_payload))
    assert parsed.steps[0].operation == "crm.read"
    stored = SimpleNamespace(definition_encrypted=encrypt_pii(json.dumps({"plan": plan_payload})))
    decoded = task_editor._decode_editor_plan(stored)
    assert decoded["task_type"] == "crm"
    assert decoded["crm_connection_ids"] == ["11"]
    assert decoded["crm_scenario_id"] == "42"
    assert decoded["crm_entity_kind"] == "contact"
    assert decoded["crm_dedup_key"] == "email"
    assert decoded["crm_destination"] == "contact_core"
    assert decoded["crm_dry_run"] == "yes"

    # Explicit live opt-in (crm_dry_run unchecked with presence marker) + two connections -> continue_partial.
    live_plan, live_labels = await task_editor.crm_plan(
        _ListSession(connections=[conn1, conn2], scenario=scenario),
        (1, 7, "owner"),
        {
            "task_type": "crm",
            "crm_connection_ids": ["11", "12"],
            "crm_scenario_id": "42",
            "crm_dry_run_present": "1",
        },
    )
    assert [item["name"] for item in live_labels] == ["Bitrix Main", "Bitrix Branch"]
    assert [b["resource_id"] for b in live_plan["bindings"]] == [11, 12]
    assert live_plan["steps"][0]["on_failure"] == "continue_partial"
    assert live_plan["steps"][0]["parameters"]["dry_run"] is False


def test_task_editor_automation_template_gates_crm_section_by_connector():
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    from app.services.task_editor_drafts import clean_fields

    templates_dir = Path(__file__).resolve().parents[2] / "app/web/templates"
    env = Environment(loader=FileSystemLoader(str(templates_dir)), autoescape=select_autoescape())
    tpl = env.get_template("web/_task_editor_automation.html")

    base_ctx = {
        "human_fields": True,
        "task_type": "manual",
        "values": {},
        "selected_sources": [],
        "timezone_name": "UTC",
        "automation": {
            "platforms": {},
            "sources": [],
            "connections": [],
            "crm_connections": [],
            "has_crm_connection": False,
            "scenarios": [(1, "Social Monitor"), (2, "CRM Contacts")],
            "scenario_descriptions": {},
            "scenario_task_types": {"1": "social", "2": "crm"},
            "scenario_defaults": {},
            "can_create_scenario": False,
            "can_digest": False,
        },
    }
    html_without_crm = tpl.render(**base_ctx)
    assert "data-crm-task-choice" not in html_without_crm
    assert 'data-task-step="crm"' not in html_without_crm

    ctx_with_crm = {
        **base_ctx,
        "automation": {
            **base_ctx["automation"],
            "has_crm_connection": True,
            "crm_connections": [{"id": 11, "label": "Bitrix24 Main", "ready": True, "is_crm": True}],
        },
    }
    html_with_crm = tpl.render(**ctx_with_crm)
    assert "data-crm-task-choice" in html_with_crm
    assert 'data-task-step="crm"' in html_with_crm
    assert "Bitrix24 Main" in html_with_crm
    assert "CRM Contacts" in html_with_crm
    assert 'name="crm_dry_run" value="yes" checked' in html_with_crm

    cleaned = clean_fields(
        {
            "task_type": "crm",
            "crm_scenario_id": "2",
            "crm_entity_kind": "contact",
            "crm_dedup_key": "email",
            "crm_destination": "contact_core",
            "crm_dry_run": "yes",
            "crm_max_items": "200",
        }
    )
    assert cleaned["task_type"] == "crm"
    assert cleaned["crm_dry_run"] == "yes"
