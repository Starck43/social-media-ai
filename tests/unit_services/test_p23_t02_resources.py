"""P23-T02: Operation-level resource compatibility, discovery without selection, and binding validation."""

from __future__ import annotations

import json
from dataclasses import asdict
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

from app.core.permissions import permission_scope, resolve_permission_key
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import task_capabilities as catalog
from app.integrations.catalog.task_capabilities import (
    Direction,
    OperationInputPort,
    OperationSpec,
    ResourceKind,
    TaskKind,
)
from app.integrations.task_resource_pins import (
    TelegramGrantPin,
    WorkspaceAccountPin,
    WorkspaceConnectionPin,
    binding_identity,
)
from app.integrations.task_resources import (
    ResolutionIssue,
    ResourceSelection,
    ScopedResource,
    SelectionStatus,
    resolve_task_resource,
    validate_operation_selection,
)
from app.services import task_source_eligibility as eligibility
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from tests.shared.execution_plan_payloads import mail_plan

__source_only__ = True


def _actor_user(user_id: int = 10, *, is_active: bool = True) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, is_active=is_active, is_superuser=False, role=None, role_id=None)


def _grants(*codenames: str) -> frozenset[tuple[str, Any]]:
    pairs = set()
    for code in codenames:
        resolved = resolve_permission_key(code)
        assert resolved is not None
        pairs.add((resolved[0].model_name, resolved[1]))
    return frozenset(pairs)


def _make_connection(
    *,
    conn_id: int = 41,
    tenant_id: int = 7,
    owner_user_id: int = 10,
    provider_id: str = "gmail",
    auth_method: str = "app_password",
    account_key: str = "hidden@corp.invalid",
    label: str = "Hidden Corp Mailbox",
    state: str = "verified",
    is_active: bool = True,
    schema_version: int = 1,
    config: dict[str, Any] | None = None,
    platform: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=conn_id,
        tenant_id=tenant_id,
        owner_user_id=owner_user_id,
        provider_id=provider_id,
        platform=platform or provider_id,
        auth_method=auth_method,
        account_key=account_key,
        label=label,
        state=state,
        is_active=is_active,
        schema_version=schema_version,
        config=config if config is not None else {},
    )


def _disk_policy_config(root: str = "/contracts", restrictions: list[str] | None = None) -> dict[str, Any]:
    return {"file_policy": {"version": 1, "root": root, "restrictions": restrictions or []}}


def _patch_task_resources_boundary(
    monkeypatch: pytest.MonkeyPatch,
    *,
    connections: dict[tuple[int, int, int], SimpleNamespace] | None = None,
    secrets: set[int] | None = None,
    mail_folders: dict[int, tuple[str, ...]] | None = None,
    sources: dict[tuple[int, int], SimpleNamespace] | None = None,
    vk_access_result: SimpleNamespace | None = None,
    telegram_grants: dict[int, SimpleNamespace] | None = None,
) -> None:
    from app.integrations import task_resources as tr
    from app.services.social.connector_authorizations import AuthorizationUnavailable

    connections = connections or {}
    secrets = secrets if secrets is not None else set()
    mail_folders = mail_folders or {}
    sources = sources or {}
    telegram_grants = telegram_grants or {}

    async def fake_authorize(_session, tenant_id, actor_id, *, require_source_view=True):
        if tenant_id <= 0 or actor_id <= 0:
            raise PermissionError("denied")

    async def fake_connection(_session, tenant_id, actor_id, connection_id):
        row = connections.get((tenant_id, actor_id, connection_id))
        if row is None:
            raise PermissionError("connection_unavailable")
        return row

    async def fake_secret_issue(_session, row):
        return None if row.id in secrets else ResolutionIssue.REAUTH

    def fake_imap_folders(row):
        return mail_folders.get(row.id, ("INBOX",))

    async def fake_vk_check(selection, *, tenant_id, actor_id, required_methods=None, allow_expired=False):
        if vk_access_result is not None:
            return vk_access_result
        return SimpleNamespace(allowed=True, reason="ok")

    def fake_tg_grant(source):
        grant = telegram_grants.get(source.id)
        if grant is None:
            raise AuthorizationUnavailable("missing_grant")
        return grant

    async def fake_inspect_grant(_session, _grant):
        return None

    monkeypatch.setattr(tr, "_authorize", fake_authorize)
    monkeypatch.setattr(tr, "_connection", fake_connection)
    monkeypatch.setattr(tr, "_account_secret_issue", fake_secret_issue)
    monkeypatch.setattr(tr, "get_imap_folders", fake_imap_folders)
    monkeypatch.setattr(tr, "check_canonical_read_access", fake_vk_check)
    monkeypatch.setattr(tr, "source_grant_selection", fake_tg_grant)
    monkeypatch.setattr(tr, "_inspect_source_grant", fake_inspect_grant)

    class _SocialSession:
        async def scalar(self, query):
            compiled = query.compile()
            params = compiled.params
            source_id = next((v for k, v in params.items() if "id" in k and type(v) is int and v >= 200), None)
            tenant_id = next((v for k, v in params.items() if "tenant" in k and type(v) is int), 7)
            row = sources.get((tenant_id, source_id))
            if row is not None and not getattr(row, "is_active", True):
                return None
            return row

    return _SocialSession()


def test_operation_specs_separate_crm_disk_manual_and_support_explicit_test_only_deal_review() -> None:
    # Current operations have read ports and empty write/destination ports.
    for op in ("social.collect", "social.cached", "mail.read_headers", "disk.list_folder", "crm.read"):
        spec = catalog.operation_spec(op)
        assert spec is not None
        assert spec.requires_connection is True
        assert spec.inputs and all(port.direction == Direction.READ for port in spec.inputs)
        assert spec.destinations == ()
        assert catalog.operation_ports(op, Direction.WRITE) == ()
        assert catalog.operation_ports(op, Direction.READ)

    # Contact count (crm.read) never offers a disk, ERP, or local gateway.
    crm_ports = catalog.operation_ports("crm.read", Direction.READ)
    assert crm_ports
    assert {cap.kind for _, cap, _ in crm_ports} == {ResourceKind.CRM}
    assert {cap.provider for _, cap, _ in crm_ports} == {"bitrix24"}
    assert all(cap.kind != ResourceKind.DISK_FOLDER for _, cap, _ in crm_ports)
    assert all(cap.provider != "local_gateway" for _, cap, _ in crm_ports)

    # Disk list_folder never offers CRM, ERP, or local gateway.
    disk_ports = catalog.operation_ports("disk.list_folder", Direction.READ)
    assert disk_ports
    assert {cap.kind for _, cap, _ in disk_ports} == {ResourceKind.DISK_FOLDER}
    assert {cap.provider for _, cap, _ in disk_ports} == {"yandex_disk", "mailru_cloud"}

    # Unsupported operation fails closed.
    assert catalog.operation_spec("erp.sync") is None
    assert catalog.operation_ports("erp.sync", Direction.READ) == ()
    assert catalog.operation_ports("erp.sync", Direction.WRITE) == ()

    # Manual task needs no connection and declares no source or destination ports.
    assert catalog.task_source_ports(TaskKind.MANUAL, Direction.READ) == ()
    assert catalog.task_source_ports(TaskKind.MANUAL, Direction.WRITE) == ()

    # Deal review can use a separate folder input ONLY when that operation explicitly declares it.
    deal_review = OperationSpec(
        operation="crm.deal_review",
        task_kinds=(TaskKind.CRM,),
        inputs=(
            OperationInputPort(
                "crm_connection", ResourceKind.CRM, Direction.READ, required=True, capability_operation="crm.read"
            ),
            OperationInputPort(
                "attachments_folder",
                ResourceKind.DISK_FOLDER,
                Direction.READ,
                required=False,
                capability_operation="disk.list_folder",
            ),
        ),
        destinations=(),
        requires_connection=True,
    )
    custom_specs = MappingProxyType({**catalog.OPERATION_SPECS, "crm.deal_review": deal_review})
    deal_ports = catalog.operation_ports("crm.deal_review", Direction.READ, operation_specs=custom_specs)
    assert {cap.kind for _, cap, _ in deal_ports} == {ResourceKind.CRM, ResourceKind.DISK_FOLDER}
    assert {port.name for _, _, port in deal_ports} == {"crm_connection", "attachments_folder"}
    assert catalog.operation_ports("crm.deal_review", Direction.WRITE, operation_specs=custom_specs) == ()

    # Meanwhile canonical crm.read and disk.list_folder remain completely distinct (no blanket opt-in).
    assert {
        cap.kind for _, cap, _ in catalog.operation_ports("crm.read", Direction.READ, operation_specs=custom_specs)
    } == {ResourceKind.CRM}
    assert {
        cap.kind
        for _, cap, _ in catalog.operation_ports("disk.list_folder", Direction.READ, operation_specs=custom_specs)
    } == {ResourceKind.DISK_FOLDER}
    assert "crm.deal_review" not in catalog.OPERATION_SPECS


def test_two_permitted_folders_in_one_account_have_distinct_identities_and_disk_discovery_stays_single_root() -> None:
    mail_conn = _make_connection(conn_id=50, provider_id="gmail", auth_method="app_password")
    mail_pin = asdict(WorkspaceAccountPin.from_connection(mail_conn))
    inbox = {"resource_id": 50, "capability": "gmail.headers.read", "path": "INBOX", "credential_pin": mail_pin}
    archive = {"resource_id": 50, "capability": "gmail.headers.read", "path": "Archive", "credential_pin": mail_pin}
    assert binding_identity(inbox) != binding_identity(archive)
    assert binding_identity(inbox) == binding_identity(dict(inbox))

    disk_conn = _make_connection(
        conn_id=51,
        provider_id="yandex_disk",
        auth_method="oauth_token",
        config=_disk_policy_config("/"),
    )
    disk_pin = asdict(WorkspaceAccountPin.from_connection(disk_conn))
    folder_a = {
        "resource_id": 51,
        "capability": "yandex_disk.folders.list",
        "path": "/contracts",
        "credential_pin": disk_pin,
    }
    folder_b = {
        "resource_id": 51,
        "capability": "yandex_disk.folders.list",
        "path": "/invoices",
        "credential_pin": disk_pin,
    }
    assert binding_identity(folder_a) != binding_identity(folder_b)
    # Disk discovery still reads only the one configured root (does not widen for T04).
    assert eligibility._paths(disk_conn, ResourceKind.DISK_FOLDER) == ("/",)

    # Pin rotation invalidates identity.
    rotated_conn = _make_connection(
        conn_id=50, provider_id="gmail", auth_method="app_password", account_key="rotated@corp.invalid"
    )
    rotated_pin = asdict(WorkspaceAccountPin.from_connection(rotated_conn))
    inbox_rotated = {**inbox, "credential_pin": rotated_pin}
    assert binding_identity(inbox_rotated) != binding_identity(inbox)


@pytest.mark.asyncio
async def test_selection_validation_parity_for_mail_disk_social_and_crm(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.types import PlatformType

    mail_conn = _make_connection(
        conn_id=101,
        provider_id="gmail",
        auth_method="app_password",
        account_key="secret-mail@corp.invalid",
        label="Secret CEO Mail",
    )
    disk_conn = _make_connection(
        conn_id=102,
        provider_id="yandex_disk",
        auth_method="oauth_token",
        account_key="secret-disk@corp.invalid",
        label="Secret Legal Disk",
        config=_disk_policy_config("/"),
    )
    crm_conn = _make_connection(
        conn_id=103,
        provider_id="bitrix24",
        auth_method="oauth2",
        account_key="portal:secret-crm-portal",
        label="Secret Bitrix Portal",
    )
    vk_source = SimpleNamespace(
        id=201,
        tenant_id=7,
        owner_user_id=10,
        is_active=True,
        platform=SimpleNamespace(platform_type=PlatformType.VK, is_active=True),
        params={},
    )
    tg_source = SimpleNamespace(
        id=202,
        tenant_id=7,
        owner_user_id=10,
        is_active=True,
        platform=SimpleNamespace(platform_type=PlatformType.TELEGRAM, is_active=True),
        params={},
    )
    tg_grant = SimpleNamespace(owner_user_id=10, grant_id=88, authorization_revision=3)

    social_session = _patch_task_resources_boundary(
        monkeypatch,
        connections={
            (7, 10, 101): mail_conn,
            (7, 10, 102): disk_conn,
            (7, 10, 103): crm_conn,
        },
        secrets={101, 102, 103},
        mail_folders={101: ("INBOX", "Archive")},
        sources={(7, 201): vk_source, (7, 202): tg_source},
        telegram_grants={202: tg_grant},
    )

    mail_pin = asdict(WorkspaceAccountPin.from_connection(mail_conn))
    disk_pin = asdict(WorkspaceAccountPin.from_connection(disk_conn))
    crm_pin = asdict(WorkspaceConnectionPin.from_connection(crm_conn))
    vk_pin = {"kind": "vk_credential", "selection": {"mode": "user", "credential_id": 9}}
    tg_pin = asdict(TelegramGrantPin(88, 3))

    # 1. Missing required input when NO binding was selected (even when eligible folders exist!).
    missing = await validate_operation_selection(
        None, tenant_id=7, actor_id=10, operation="disk.list_folder", binding=None
    )
    assert missing.status == SelectionStatus.MISSING_REQUIRED_INPUT
    assert missing.selected is False
    assert missing.runnable is False
    assert missing.resource is None
    assert missing.next_action == "select_resource"

    # 2. Valid explicit selections across mail (two folders in one account), disk (two policy-authorized folders),
    #    social (VK + Telegram), and CRM.
    inbox_check = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="mail.read_headers",
        binding={"resource_id": 101, "capability": "gmail.headers.read", "path": "INBOX", "credential_pin": mail_pin},
    )
    archive_check = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="mail.read_headers",
        binding={"resource_id": 101, "capability": "gmail.headers.read", "path": "Archive", "credential_pin": mail_pin},
    )
    assert inbox_check.status == archive_check.status == SelectionStatus.READY
    assert inbox_check.selected and archive_check.selected
    assert inbox_check.runnable and archive_check.runnable
    assert inbox_check.binding_id != archive_check.binding_id

    disk_a = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="disk.list_folder",
        binding={
            "resource_id": 102,
            "capability": "yandex_disk.folders.list",
            "path": "/contracts",
            "credential_pin": disk_pin,
        },
    )
    disk_b = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="disk.list_folder",
        binding={
            "resource_id": 102,
            "capability": "yandex_disk.folders.list",
            "path": "/invoices",
            "credential_pin": disk_pin,
        },
    )
    assert disk_a.status == disk_b.status == SelectionStatus.READY
    assert disk_a.binding_id != disk_b.binding_id

    vk_check = await validate_operation_selection(
        social_session,
        tenant_id=7,
        actor_id=10,
        operation="social.collect",
        binding={"resource_id": 201, "capability": "vk.posts.read", "credential_pin": vk_pin},
    )
    assert vk_check.status == SelectionStatus.READY and vk_check.selected and vk_check.runnable

    from app.integrations import task_resources as tr

    monkeypatch.setattr(tr.settings, "TELEGRAM_ACCOUNT_RUNTIME_ENABLED", True, raising=False)
    tg_check = await validate_operation_selection(
        social_session,
        tenant_id=7,
        actor_id=10,
        operation="social.collect",
        binding={"resource_id": 202, "capability": "telegram.session.read", "credential_pin": tg_pin},
    )
    assert tg_check.status == SelectionStatus.READY and tg_check.selected and tg_check.runnable

    # CRM selection MUST be rejected when the release gate is closed.
    monkeypatch.setenv("CRM_READ_RELEASED", "0")
    crm_closed = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="crm.read",
        binding={"resource_id": 103, "capability": "bitrix24.contacts.list", "path": None, "credential_pin": crm_pin},
    )
    assert crm_closed.status == SelectionStatus.UNAVAILABLE and not crm_closed.selected and not crm_closed.runnable

    # Opening the release gate makes the verified CRM binding runnable.
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    crm_check = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="crm.read",
        binding={"resource_id": 103, "capability": "bitrix24.contacts.list", "path": None, "credential_pin": crm_pin},
    )
    assert crm_check.status == SelectionStatus.READY and crm_check.selected and crm_check.runnable

    # 3. Unsupported operation & write direction on read-only operation.
    unsupported = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="erp.sync",
        binding={"resource_id": 103, "capability": "bitrix24.contacts.list", "path": None, "credential_pin": crm_pin},
    )
    assert unsupported.status == SelectionStatus.UNSUPPORTED_OPERATION
    assert not unsupported.selected and not unsupported.runnable

    write_attempt = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="disk.list_folder",
        direction=Direction.WRITE,
        binding={
            "resource_id": 102,
            "capability": "yandex_disk.folders.list",
            "path": "/contracts",
            "credential_pin": disk_pin,
        },
    )
    assert write_attempt.status == SelectionStatus.READ_ONLY
    assert not write_attempt.selected and not write_attempt.runnable

    # 4. Wrong operation / wrong capability / wrong mode.
    wrong_op = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="crm.read",
        binding={
            "resource_id": 102,
            "capability": "yandex_disk.folders.list",
            "path": "/contracts",
            "credential_pin": disk_pin,
        },
    )
    assert wrong_op.status == SelectionStatus.UNAVAILABLE and not wrong_op.runnable

    wrong_cap = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="crm.read",
        binding={
            "resource_id": 103,
            "capability": "external_task.transition.v1",
            "path": None,
            "credential_pin": crm_pin,
        },
    )
    assert wrong_cap.status == SelectionStatus.UNSUPPORTED_OPERATION and not wrong_cap.runnable

    # 5. Stale pin & reauth_required (remedy leaks NO hidden account, email, path, or secret).
    stale_pin = asdict(
        WorkspaceAccountPin.from_connection(
            _make_connection(conn_id=102, provider_id="yandex_disk", auth_method="oauth_token", account_key="old@x")
        )
    )
    stale = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="disk.list_folder",
        binding={
            "resource_id": 102,
            "capability": "yandex_disk.folders.list",
            "path": "/contracts",
            "credential_pin": stale_pin,
        },
    )
    assert stale.status == SelectionStatus.REAUTH_REQUIRED
    assert stale.next_action == "reconnect_account"
    assert not stale.selected and not stale.runnable
    stale_text = json.dumps(stale.to_dict(), ensure_ascii=False)
    for secret in ("secret-disk@corp.invalid", "Secret Legal Disk", "/contracts", "old@x"):
        assert secret not in stale_text

    # 6. Cross-tenant, wrong actor/account, revoked access, and forged binding.
    cross_tenant = await validate_operation_selection(
        None,
        tenant_id=99,
        actor_id=10,
        operation="disk.list_folder",
        binding={
            "resource_id": 102,
            "capability": "yandex_disk.folders.list",
            "path": "/contracts",
            "credential_pin": disk_pin,
        },
    )
    assert cross_tenant.status == SelectionStatus.UNAVAILABLE and not cross_tenant.runnable
    assert "Secret Legal Disk" not in json.dumps(cross_tenant.to_dict(), ensure_ascii=False)
    assert "/contracts" not in json.dumps(cross_tenant.to_dict(), ensure_ascii=False)

    wrong_actor = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=999,
        operation="mail.read_headers",
        binding={"resource_id": 101, "capability": "gmail.headers.read", "path": "INBOX", "credential_pin": mail_pin},
    )
    assert wrong_actor.status == SelectionStatus.UNAVAILABLE and not wrong_actor.runnable
    assert "Secret CEO Mail" not in json.dumps(wrong_actor.to_dict(), ensure_ascii=False)

    forged = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="mail.read_headers",
        binding={
            "resource_id": 101,
            "capability": "gmail.headers.read",
            "path": "INBOX",
            "credential_pin": {"kind": "account", "digest": "f" * 64, "connection_id": None},
            "selected": True,  # forged extra field must be rejected
        },
    )
    assert forged.status == SelectionStatus.UNAVAILABLE and not forged.runnable

    # Access revoked after selection: connection deactivated -> unavailable, no runnable binding.
    mail_conn.is_active = False
    revoked = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="mail.read_headers",
        binding={"resource_id": 101, "capability": "gmail.headers.read", "path": "INBOX", "credential_pin": mail_pin},
    )
    assert revoked.status == SelectionStatus.UNAVAILABLE
    assert not revoked.selected and not revoked.runnable

    # Telegram stale authorization_revision -> reauth_required.
    stale_tg = await validate_operation_selection(
        social_session,
        tenant_id=7,
        actor_id=10,
        operation="social.collect",
        binding={
            "resource_id": 202,
            "capability": "telegram.session.read",
            "credential_pin": asdict(TelegramGrantPin(88, 2)),
        },
    )
    assert stale_tg.status == SelectionStatus.REAUTH_REQUIRED and not stale_tg.runnable


@pytest.mark.asyncio
async def test_eligible_sources_discovery_has_no_selection_preserves_existing_shape_and_handles_reauth_and_manual(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager

    disk_conn = _make_connection(
        conn_id=301,
        provider_id="yandex_disk",
        auth_method="oauth_token",
        account_key="owner@disk.invalid",
        label="Договоры",
        config=_disk_policy_config("/contracts"),
    )
    reauth_mail_conn = _make_connection(
        conn_id=302,
        provider_id="gmail",
        auth_method="app_password",
        account_key="private-reauth@corp.invalid",
        label="Private Reauth Inbox",
        state="reauth",
    )

    class _FakeSession:
        def __init__(self, rows: list[SimpleNamespace]):
            self._rows = rows

        async def scalars(self, query):
            text = str(query)
            # Distinguish verified-connection query vs reauth-hint query.
            if "state =" in text or "workspace_connections.state" in text:
                if any(r.state == "verified" for r in self._rows):
                    return [r for r in self._rows if r.state == "verified"]
            return list(self._rows)

    active_rows: list[SimpleNamespace] = []

    @asynccontextmanager
    async def fake_session_maker():
        yield _FakeSession(active_rows)

    async def fake_action_actor(_session, _action):
        return (7, 10)

    monkeypatch.setattr(eligibility, "async_session_maker", fake_session_maker)
    monkeypatch.setattr(eligibility.task_service, "action_actor", fake_action_actor)
    _patch_task_resources_boundary(
        monkeypatch,
        connections={(7, 10, 301): disk_conn, (7, 10, 302): reauth_mail_conn},
        secrets={301, 302},
        mail_folders={302: ("INBOX",)},
    )

    actor = _actor_user(10)
    perms = _grants("planner.task.view", "planner.task.update", "collection.source.view")

    with tenant_scope(7), permission_scope(actor, is_owner=False, member_grants=perms):
        # 1. Title-only manual note needs no connection.
        manual = await eligibility.eligible_sources("manual")
        assert manual["task_kind"] == "manual"
        assert manual["sources"] == []
        assert manual["destinations"] == []
        assert manual["requires_connection"] is False
        assert manual["readiness"] == "ready"
        assert manual["next_action"] == "none"

        # 2. Sole eligible disk folder is ONLY a candidate (selected=False), never auto-selected!
        active_rows[:] = [disk_conn]
        docs = await eligibility.eligible_sources("documents")
        assert docs["task_kind"] == "documents"
        assert docs["truncated"] is False
        assert docs["destinations"] == []
        assert len(docs["sources"]) == 1
        choice = docs["sources"][0]
        assert choice["selected"] is False
        assert choice["direction"] == "read"
        assert choice["readiness"] == "ready"
        assert choice["disk_key"] == eligibility.disk_choice_key(choice["binding"])
        assert choice["binding_id"] == binding_identity(choice["binding"])
        assert set(choice["binding"]) == {"resource_id", "capability", "path", "credential_pin"}
        (op_entry,) = docs["operations"]
        assert op_entry["operation"] == "disk.list_folder"
        assert op_entry["selected"] is False
        assert op_entry["destinations"] == []
        assert op_entry["permitted_directions"] == ["read"]
        assert op_entry["next_action"] == "select_resource"
        assert [inp["resource_kind"] for inp in op_entry["required_inputs"]] == ["disk_folder"]

        # Matching selection check accepts the exact discovered binding.
        check = await validate_operation_selection(
            None, tenant_id=7, actor_id=10, operation="disk.list_folder", binding=choice["binding"]
        )
        assert check.status == SelectionStatus.READY
        assert check.selected is True
        assert check.runnable is True
        assert check.binding_id == choice["binding_id"]

        # 3. Reauth connection returns safe generic remedy without leaking label/email.
        active_rows[:] = [reauth_mail_conn]
        mail = await eligibility.eligible_sources("mail")
        assert mail["sources"] == []
        assert mail["destinations"] == []
        (mail_op,) = mail["operations"]
        assert mail_op["operation"] == "mail.read_headers"
        assert mail_op["readiness"] == "reauth_required"
        assert mail_op["next_action"] == "reconnect_account"
        mail_blob = json.dumps(mail, ensure_ascii=False)
        assert "private-reauth@corp.invalid" not in mail_blob
        assert "Private Reauth Inbox" not in mail_blob


@pytest.mark.asyncio
async def test_operation_discovery_supports_test_only_deal_review_without_polluting_crm_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import asynccontextmanager

    crm_conn = _make_connection(
        conn_id=401,
        provider_id="bitrix24",
        auth_method="oauth2",
        account_key="portal:t02",
        label="Bitrix24 CRM",
    )
    disk_conn = _make_connection(
        conn_id=402,
        provider_id="yandex_disk",
        auth_method="oauth_token",
        account_key="disk:t02",
        label="Deal Files",
        config=_disk_policy_config("/deals"),
    )

    class _FakeSession:
        async def scalars(self, query):
            return [crm_conn, disk_conn]

    @asynccontextmanager
    async def fake_session_maker():
        yield _FakeSession()

    async def fake_action_actor(_session, _action):
        return (7, 10)

    monkeypatch.setattr(eligibility, "async_session_maker", fake_session_maker)
    monkeypatch.setattr(eligibility.task_service, "action_actor", fake_action_actor)
    from app.integrations.bitrix24 import crm_read

    monkeypatch.setattr(crm_read, "resolve_gate", lambda: SimpleNamespace(permitted=True))
    _patch_task_resources_boundary(
        monkeypatch,
        connections={(7, 10, 401): crm_conn, (7, 10, 402): disk_conn},
        secrets={401, 402},
    )

    deal_review = OperationSpec(
        operation="crm.deal_review",
        task_kinds=(TaskKind.CRM,),
        inputs=(
            OperationInputPort(
                "crm_connection", ResourceKind.CRM, Direction.READ, required=True, capability_operation="crm.read"
            ),
            OperationInputPort(
                "attachments_folder",
                ResourceKind.DISK_FOLDER,
                Direction.READ,
                required=False,
                capability_operation="disk.list_folder",
            ),
        ),
        destinations=(),
        requires_connection=True,
    )
    custom_specs = MappingProxyType({**catalog.OPERATION_SPECS, "crm.deal_review": deal_review})

    actor = _actor_user(10)
    perms = _grants("planner.task.view", "planner.task.update", "collection.source.view")
    with tenant_scope(7), permission_scope(actor, is_owner=False, member_grants=perms):
        # Contact count (crm.read) NEVER offers a disk.
        contacts = await eligibility.eligible_operation_resources("crm.read")
        assert contacts["operation"] == "crm.read"
        assert contacts["selected"] is False
        assert contacts["destinations"] == []
        assert contacts["sources"]
        assert {item["resource_kind"] for item in contacts["sources"]} == {"crm"}

        assert {item["binding"]["capability"] for item in contacts["sources"]} == _CRM_LISTS
        crm = await eligibility.eligible_sources("crm")
        assert {item["binding"]["capability"] for item in crm["sources"]} == _CRM_LISTS
        assert {item["capability"] for item in crm["capabilities"]} == _CRM_LISTS

        # Explicitly declared deal review offers BOTH CRM and separate disk folder input.
        review = await eligibility.eligible_operation_resources("crm.deal_review", operation_specs=custom_specs)
        assert review["operation"] == "crm.deal_review"
        assert review["selected"] is False
        assert review["destinations"] == []
        assert {item["resource_kind"] for item in review["sources"]} == {"crm", "disk_folder"}
        assert {slot["name"] for slot in review["required_inputs"]} == {"crm_connection"}
        assert {slot["name"] for slot in review["optional_inputs"]} == {"attachments_folder"}

        # Unsupported operation returns clean empty discovery with safe next action.
        erp = await eligibility.eligible_operation_resources("erp.sync")
        assert erp["readiness"] == "unsupported_operation"
        assert erp["sources"] == []
        assert erp["destinations"] == []
        assert erp["selected"] is False


@pytest.mark.asyncio
async def test_api_web_agent_cli_surfaces_validate_strict_schema_and_agree_for_all_kinds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real FastAPI /api/v2/tasks/eligible-sources strict TaskSourceList response validation & cross-surface parity."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from pydantic import ValidationError

    from app.agent.toolset import work_tasks as agent_tool
    from app.api.v2 import tasks as api_tasks
    from app.schemas.work_tasks import TaskSourceList
    from app.web import task_surface as web_surface
    from cli.commands import work_tasks as cli_tasks

    disk_conn = _make_connection(
        conn_id=601,
        provider_id="mailru_cloud",
        auth_method="app_password",
        label="Cloud Contracts",
        config=_disk_policy_config("/contracts"),
    )
    mail_conn = _make_connection(
        conn_id=602,
        provider_id="mailru_mail",
        auth_method="app_password",
        label="Work Inbox",
        config={"folders": ["INBOX", "Invoices"]},
    )
    crm_conn = _make_connection(
        conn_id=603,
        provider_id="bitrix24",
        auth_method="oauth_token",
        label="Bitrix Main",
        account_key="portal.bitrix24.invalid",
        config={"domain": "portal.bitrix24.invalid"},
    )
    disk_pin = {
        "kind": "account",
        "digest": WorkspaceAccountPin.from_connection(disk_conn).digest,
        "connection_id": None,
    }
    mail_pin = {
        "kind": "account",
        "digest": WorkspaceAccountPin.from_connection(mail_conn).digest,
        "connection_id": None,
    }
    crm_pin = {"kind": "connection", "digest": WorkspaceConnectionPin.from_connection(crm_conn).digest}
    vk_pin = {"kind": "vk_credential", "selection": {"mode": "user", "credential_id": 5}}

    def _make_sample_payload(task_kind: str) -> dict:
        if task_kind == "manual":
            return {
                "task_kind": "manual",
                "capabilities": [],
                "sources": [],
                "destinations": [],
                "operations": [],
                "requires_connection": False,
                "readiness": "ready",
                "next_action": "none",
                "remedy": None,
                "truncated": False,
            }
        if task_kind == "web":
            return {
                "task_kind": "web",
                "capabilities": [],
                "sources": [],
                "destinations": [],
                "operations": [
                    {
                        "operation": "web.search",
                        "requires_connection": False,
                        "required_inputs": [],
                        "optional_inputs": [],
                        "permitted_directions": ["read"],
                        "sources": [],
                        "destinations": [],
                        "selected": False,
                        "readiness": "ready",
                        "next_action": "none",
                        "remedy": None,
                    }
                ],
                "requires_connection": False,
                "readiness": "ready",
                "next_action": "none",
                "remedy": None,
                "truncated": False,
                "public_search": {
                    "label": "Global Web Search",
                    "operation": "web.search",
                    "parameters": {"source": "global_web"},
                    "available": True,
                    "state": "ready",
                },
            }
        if task_kind == "work":
            planner_choice = {
                "label": "Мои задачи планировщика",
                "provider": "planner",
                "resource_kind": "planner_calendar",
                "operations": ["planner.read_calendar"],
                "binding": {
                    "resource_id": 7,
                    "capability": "planner.calendar.read",
                    "path": "planner:mine",
                    "credential_pin": None,
                },
            }
            return {
                "task_kind": "work",
                "capabilities": [
                    {
                        "provider": "planner",
                        "capability": "planner.calendar.read",
                        "operation": "planner.read_calendar",
                        "resource_kind": "planner_calendar",
                        "direction": "read",
                    }
                ],
                "sources": [planner_choice],
                "destinations": [],
                "operations": [
                    {
                        "operation": "planner.read_calendar",
                        "requires_connection": False,
                        "required_inputs": [],
                        "optional_inputs": [],
                        "permitted_directions": ["read"],
                        "sources": [planner_choice],
                        "destinations": [],
                        "selected": False,
                        "readiness": "ready",
                        "next_action": "none",
                        "remedy": None,
                    }
                ],
                "requires_connection": False,
                "readiness": "ready",
                "next_action": "none",
                "remedy": None,
                "truncated": False,
                "provider_inventory": [
                    {
                        "provider_id": "planner",
                        "label": "Планировщик",
                        "category": "planner_calendar",
                        "availability": "available",
                        "reason": "first_party_ready",
                        "selectable": True,
                        "read_only": True,
                        "fixture_only": False,
                        "accounts": [],
                    }
                ],
            }
        if task_kind == "documents":
            binding = {
                "resource_id": 601,
                "capability": "mailru_cloud.folders.list",
                "path": "/contracts",
                "credential_pin": disk_pin,
            }
            choice = {
                "label": "Cloud Contracts",
                "provider": "mailru_cloud",
                "resource_kind": "disk_folder",
                "direction": "read",
                "operations": ["disk.list_folder"],
                "binding_id": binding_identity(binding),
                "selected": False,
                "readiness": "ready",
                "binding": binding,
                "disk_key": eligibility.disk_choice_key(binding),
                "disk_name": "Облако Mail.ru · Cloud Contracts · /contracts",
            }
            return {
                "task_kind": "documents",
                "capabilities": [
                    {
                        "provider": "mailru_cloud",
                        "capability": "mailru_cloud.folders.list",
                        "operation": "disk.list_folder",
                        "resource_kind": "disk_folder",
                        "direction": "read",
                    }
                ],
                "sources": [choice],
                "destinations": [],
                "operations": [
                    {
                        "operation": "disk.list_folder",
                        "requires_connection": True,
                        "required_inputs": [
                            {
                                "name": "disk_folder",
                                "resource_kind": "disk_folder",
                                "direction": "read",
                                "required": True,
                            }
                        ],
                        "optional_inputs": [],
                        "permitted_directions": ["read"],
                        "sources": [choice],
                        "destinations": [],
                        "selected": False,
                        "readiness": "ready",
                        "next_action": "select_resource",
                        "remedy": "Выберите ресурс для этой операции.",
                    }
                ],
                "requires_connection": True,
                "readiness": "ready",
                "next_action": "select_resource",
                "remedy": "Выберите ресурс для этой операции.",
                "truncated": False,
            }
        if task_kind == "mail":
            binding = {
                "resource_id": 602,
                "capability": "mailru_mail.headers.read",
                "path": "INBOX",
                "credential_pin": mail_pin,
            }
            choice = {
                "label": "Work Inbox",
                "provider": "mailru_mail",
                "resource_kind": "mail_folder",
                "direction": "read",
                "operations": ["mail.read_headers"],
                "binding_id": binding_identity(binding),
                "selected": False,
                "readiness": "ready",
                "binding": binding,
            }
            return {
                "task_kind": "mail",
                "capabilities": [
                    {
                        "provider": "mailru_mail",
                        "capability": "mailru_mail.headers.read",
                        "operation": "mail.read_headers",
                        "resource_kind": "mail_folder",
                        "direction": "read",
                    }
                ],
                "sources": [choice],
                "destinations": [],
                "operations": [
                    {
                        "operation": "mail.read_headers",
                        "requires_connection": True,
                        "required_inputs": [
                            {
                                "name": "mail_folder",
                                "resource_kind": "mail_folder",
                                "direction": "read",
                                "required": True,
                            }
                        ],
                        "optional_inputs": [],
                        "permitted_directions": ["read"],
                        "sources": [choice],
                        "destinations": [],
                        "selected": False,
                        "readiness": "ready",
                        "next_action": "select_resource",
                        "remedy": "Выберите ресурс для этой операции.",
                    }
                ],
                "requires_connection": True,
                "readiness": "ready",
                "next_action": "select_resource",
                "remedy": "Выберите ресурс для этой операции.",
                "truncated": False,
            }
        if task_kind == "social":
            binding = {"resource_id": 201, "capability": "vk.posts.read", "credential_pin": vk_pin}
            choice = {
                "label": "VK News",
                "provider": "vk",
                "resource_kind": "social_source",
                "direction": "read",
                "operations": ["social.collect", "social.cached"],
                "binding_id": binding_identity(binding),
                "selected": False,
                "readiness": "ready",
                "binding": binding,
            }
            return {
                "task_kind": "social",
                "capabilities": [
                    {
                        "provider": "vk",
                        "capability": "vk.posts.read",
                        "operation": "social.collect",
                        "resource_kind": "social_source",
                        "direction": "read",
                    }
                ],
                "sources": [choice],
                "destinations": [],
                "operations": [
                    {
                        "operation": "social.collect",
                        "requires_connection": True,
                        "required_inputs": [
                            {
                                "name": "source",
                                "resource_kind": "social_source",
                                "direction": "read",
                                "required": True,
                            }
                        ],
                        "optional_inputs": [],
                        "permitted_directions": ["read"],
                        "sources": [choice],
                        "destinations": [],
                        "selected": False,
                        "readiness": "ready",
                        "next_action": "select_resource",
                        "remedy": "Выберите ресурс для этой операции.",
                    }
                ],
                "requires_connection": True,
                "readiness": "ready",
                "next_action": "select_resource",
                "remedy": "Выберите ресурс для этой операции.",
                "truncated": False,
            }
        binding = {
            "resource_id": 603,
            "capability": "bitrix24.contacts.list",
            "path": None,
            "credential_pin": crm_pin,
        }
        choice = {
            "label": "Bitrix Main",
            "provider": "bitrix24",
            "resource_kind": "crm",
            "direction": "read",
            "operations": ["crm.read"],
            "binding_id": binding_identity(binding),
            "selected": False,
            "readiness": "ready",
            "binding": binding,
        }
        return {
            "task_kind": "crm",
            "capabilities": [
                {
                    "provider": "bitrix24",
                    "capability": "bitrix24.contacts.list",
                    "operation": "crm.read",
                    "resource_kind": "crm",
                    "direction": "read",
                }
            ],
            "sources": [choice],
            "destinations": [],
            "operations": [
                {
                    "operation": "crm.read",
                    "requires_connection": True,
                    "required_inputs": [
                        {
                            "name": "crm_connection",
                            "resource_kind": "crm",
                            "direction": "read",
                            "required": True,
                        }
                    ],
                    "optional_inputs": [],
                    "permitted_directions": ["read"],
                    "sources": [choice],
                    "destinations": [],
                    "selected": False,
                    "readiness": "ready",
                    "next_action": "select_resource",
                    "remedy": "Выберите ресурс для этой операции.",
                }
            ],
            "requires_connection": True,
            "readiness": "ready",
            "next_action": "select_resource",
            "remedy": "Выберите ресурс для этой операции.",
            "truncated": False,
        }

    async def fake_eligible_sources(task_kind: str):
        return _make_sample_payload(task_kind)

    monkeypatch.setattr(eligibility, "eligible_sources", fake_eligible_sources)

    app = FastAPI()
    app.include_router(api_tasks.router, prefix="/api/v2")
    app.include_router(web_surface.router, prefix="/web")
    for route in api_tasks.router.routes:
        for dep in getattr(route, "dependencies", ()):
            app.dependency_overrides[dep.dependency] = lambda: None
    # Override the exact dependency instance attached to `/tasks/eligible-sources`.
    for route in app.routes:
        if getattr(route, "path", None) == "/api/v2/tasks/eligible-sources":
            for dep in getattr(route, "dependant").dependencies:
                app.dependency_overrides[dep.call] = lambda: None
    monkeypatch.setattr(web_surface, "_can", lambda _req, _res: True)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        for task_kind in ("manual", "web", "work", "documents", "mail", "social", "crm"):
            agent_res = await agent_tool.work_task_sources(task_kind)
            # Strict Pydantic model validates every kind cleanly.
            validated = TaskSourceList.model_validate(agent_res)
            assert validated.model_dump(exclude_unset=True) == agent_res
            # Real FastAPI API route + Web route both return 200 and identical JSON (no ResponseValidationError).
            api_res = await client.get(f"/api/v2/tasks/eligible-sources?task_kind={task_kind}")
            web_res = await client.get(f"/web/tasks/eligible-sources?task_kind={task_kind}")
            assert api_res.status_code == 200, f"{task_kind}: {api_res.text}"
            assert web_res.status_code == 200
            assert api_res.json() == web_res.json() == agent_res

    # Strict validation (`extra="forbid"`) MUST still reject unknown top-level and nested keys.
    bad_top = {**_make_sample_payload("documents"), "unexpected_secret": "leak"}
    with pytest.raises(ValidationError):
        TaskSourceList.model_validate(bad_top)
    bad_choice = _make_sample_payload("documents")
    bad_choice["sources"][0]["raw_secret"] = "leak"
    with pytest.raises(ValidationError):
        TaskSourceList.model_validate(bad_choice)

    # Plan contract rejects mismatched capability-to-operation ports independently of picker output.
    plan = mail_plan(42, "0" * 64)
    assert parse_execution_plan(json.dumps(plan)).bindings[0].capability == "mailru_mail.headers.read"
    for bad_cap in (
        "yandex_disk.folders.list",
        "bitrix24.contacts.list",
        "local_gateway.search",
        "external_task.transition.v1",
    ):
        bad = {**plan, "bindings": [{**plan["bindings"][0], "capability": bad_cap}]}
        with pytest.raises(ExecutionPlanError):
            parse_execution_plan(json.dumps(bad))

    # Exercise CLI `sources_cmd` behavioral entry point via `run_as_workspace_member`.
    captured: list[object] = []

    def fake_run_as_member(_tenant, _user, body, *, console):
        captured.append(body())

    monkeypatch.setattr(cli_tasks, "run_as_workspace_member", fake_run_as_member)
    cli_tasks.sources_cmd("documents")
    assert len(captured) == 1
    assert await captured[0] == _make_sample_payload("documents")


@pytest.mark.asyncio
async def test_optional_disk_cannot_satisfy_missing_required_crm_input_and_crm_gate_blocks_all_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An optional disk input never satisfies a missing required CRM input; closed CRM gate blocks everywhere."""
    from contextlib import asynccontextmanager

    from app.services import task_execution_plans, task_run_worker

    crm_conn = _make_connection(
        conn_id=701,
        provider_id="bitrix24",
        auth_method="oauth_token",
        label="Bitrix CRM",
        account_key="crm.bitrix24.invalid",
        config={"domain": "crm.bitrix24.invalid"},
    )
    disk_conn = _make_connection(
        conn_id=702,
        provider_id="yandex_disk",
        auth_method="oauth_token",
        label="Deal Docs",
        config=_disk_policy_config("/deals"),
    )
    crm_pin = {"kind": "connection", "digest": WorkspaceConnectionPin.from_connection(crm_conn).digest}
    disk_pin = {
        "kind": "account",
        "digest": WorkspaceAccountPin.from_connection(disk_conn).digest,
        "connection_id": None,
    }
    crm_binding = {
        "name": "crm_main",
        "resource_id": 701,
        "capability": "bitrix24.contacts.list",
        "path": None,
        "credential_pin": crm_pin,
    }
    disk_binding = {
        "name": "deal_docs",
        "resource_id": 702,
        "capability": "yandex_disk.folders.list",
        "path": "/deals",
        "credential_pin": disk_pin,
    }

    _patch_task_resources_boundary(
        monkeypatch,
        connections={(7, 10, 701): crm_conn, (7, 10, 702): disk_conn},
        secrets={701, 702},
    )

    deal_review = OperationSpec(
        operation="crm.deal_review",
        task_kinds=(TaskKind.CRM,),
        inputs=(
            OperationInputPort(
                "crm_connection", ResourceKind.CRM, Direction.READ, required=True, capability_operation="crm.read"
            ),
            OperationInputPort(
                "attachments_folder",
                ResourceKind.DISK_FOLDER,
                Direction.READ,
                required=False,
                capability_operation="disk.list_folder",
            ),
        ),
        destinations=(),
        requires_connection=True,
    )
    custom_specs = MappingProxyType({**catalog.OPERATION_SPECS, "crm.deal_review": deal_review})

    # 1. Even with CRM gate open, supplying ONLY the optional disk binding MUST fail with MISSING_REQUIRED_INPUT.
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    disk_only = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="crm.deal_review",
        binding=disk_binding,
        operation_specs=custom_specs,
    )
    assert disk_only.status == SelectionStatus.MISSING_REQUIRED_INPUT
    assert not disk_only.selected and not disk_only.runnable

    # 2. Supplying required CRM alone OR CRM + optional disk succeeds when CRM gate is open.
    crm_only = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="crm.deal_review",
        bindings=[crm_binding],
        require_name=True,
        operation_specs=custom_specs,
    )
    assert crm_only.status == SelectionStatus.READY and crm_only.selected and crm_only.runnable

    both = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="crm.deal_review",
        bindings=[crm_binding, disk_binding],
        require_name=True,
        operation_specs=custom_specs,
    )
    assert both.status == SelectionStatus.READY and both.selected and both.runnable
    assert len(both.resources) == 2

    # 3. With CRM gate CLOSED, discovery for crm.deal_review does NOT report ready even when disk is connected.
    monkeypatch.setenv("CRM_READ_RELEASED", "0")

    class _FakeSession:
        async def scalars(self, _query):
            return [crm_conn, disk_conn]

    @asynccontextmanager
    async def fake_session_maker():
        yield _FakeSession()

    async def fake_action_actor(_session, _action):
        return (7, 10)

    monkeypatch.setattr(eligibility, "async_session_maker", fake_session_maker)
    monkeypatch.setattr(eligibility.task_service, "action_actor", fake_action_actor)
    actor = _actor_user(10)
    perms = _grants("planner.task.view", "planner.task.update", "collection.source.view")
    with tenant_scope(7), permission_scope(actor, is_owner=False, member_grants=perms):
        closed_review = await eligibility.eligible_operation_resources("crm.deal_review", operation_specs=custom_specs)
        assert closed_review["readiness"] == "unavailable"
        assert closed_review["next_action"] == "check_access"

    # 4. Closed CRM gate blocks canonical preview/admission (_validate_resources) AND worker (_resolve_bindings).
    crm_plan = parse_execution_plan(
        json.dumps(
            {
                "version": 1,
                "dry_run": False,
                "bindings": [crm_binding],
                "steps": [
                    {
                        "name": "crm_read",
                        "operation": "crm.read",
                        "bindings": ["crm_main"],
                        "parameters": {
                            "connection": 701,
                            "entity_kind": "contact",
                            "destination": "contact_core",
                            "dry_run": True,
                        },
                    }
                ],
            }
        )
    )
    monkeypatch.setattr(task_execution_plans, "_permits", lambda *_args: True)
    with pytest.raises(ExecutionPlanError, match="^resource_unavailable$"):
        await task_execution_plans._validate_resources(None, (7, 10, "owner"), crm_plan)

    run = SimpleNamespace(tenant_id=7, principal_id=10, admitted_inputs_encrypted="")
    with pytest.raises(task_run_worker.TaskRunStopped, match="^resource_unavailable$"):
        await task_run_worker._resolve_bindings(None, run, crm_plan, crm_plan.steps[0], {})

    # Opening the CRM gate allows BOTH preview/admission validation and worker binding resolution.
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    admitted_resources = await task_execution_plans._validate_resources(None, (7, 10, "owner"), crm_plan)
    assert len(admitted_resources) == 1 and admitted_resources[0].capability_id == "bitrix24.contacts.list"
    worker_resources = await task_run_worker._resolve_bindings(None, run, crm_plan, crm_plan.steps[0], {})
    assert len(worker_resources) == 1 and worker_resources[0].capability_id == "bitrix24.contacts.list"


@pytest.mark.asyncio
async def test_canonical_binding_representation_authority_and_provider_availability_checked_before_runnable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate canonical Binding (including `name`), current authority, and provider availability before runnable."""
    from app.integrations import task_resources as tr
    from app.services.web_research import WebResearchRefusal, web_research_service

    disk_conn = _make_connection(
        conn_id=801,
        provider_id="yandex_disk",
        auth_method="oauth_token",
        config=_disk_policy_config("/contracts"),
    )
    _patch_task_resources_boundary(monkeypatch, connections={(7, 10, 801): disk_conn}, secrets={801})
    disk_pin = {
        "kind": "account",
        "digest": WorkspaceAccountPin.from_connection(disk_conn).digest,
        "connection_id": None,
    }
    discovery_binding = {
        "resource_id": 801,
        "capability": "yandex_disk.folders.list",
        "path": "/contracts",
        "credential_pin": disk_pin,
    }
    canonical_binding = {"name": "contracts_dir", **discovery_binding}

    # Discovery binding and canonical named binding share the exact same deterministic binding_id.
    assert binding_identity(canonical_binding) == binding_identity(discovery_binding)

    ok_named = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="disk.list_folder",
        binding=canonical_binding,
        require_name=True,
    )
    assert ok_named.status == SelectionStatus.READY and ok_named.selected and ok_named.runnable
    assert ok_named.binding_id == binding_identity(discovery_binding)

    # Canonical plan Binding model instance also validates directly.
    disk_plan = parse_execution_plan(
        json.dumps(
            {
                "version": 1,
                "bindings": [canonical_binding],
                "steps": [
                    {
                        "name": "list",
                        "operation": "disk.list_folder",
                        "bindings": ["contracts_dir"],
                        "parameters": {"max_items": 10},
                    }
                ],
            }
        )
    )
    ok_model = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="disk.list_folder",
        binding=disk_plan.bindings[0],
        require_name=True,
    )
    assert ok_model.status == SelectionStatus.READY and ok_model.selected and ok_model.runnable

    # Missing name when require_name=True, invalid name syntax, forged keys, bool resource_id, or duplicate names FAIL.
    for bad in (
        discovery_binding,  # missing name with require_name=True
        {**discovery_binding, "name": "Bad Name!"},
        {**discovery_binding, "name": ""},
        {**discovery_binding, "name": "1bad"},
        {**canonical_binding, "forged_extra": True},
        {**canonical_binding, "resource_id": True},
    ):
        res = await validate_operation_selection(
            None,
            tenant_id=7,
            actor_id=10,
            operation="disk.list_folder",
            binding=bad,
            require_name=True,
        )
        assert not res.runnable and not res.selected

    dup_names = await validate_operation_selection(
        None,
        tenant_id=7,
        actor_id=10,
        operation="disk.list_folder",
        bindings=[canonical_binding, canonical_binding],
        require_name=True,
    )
    assert not dup_names.runnable and not dup_names.selected

    # Connectionless `web.search` MUST check current authority AND provider availability before reporting runnable.
    monkeypatch.setattr(web_research_service, "deployment", None)
    monkeypatch.setattr(
        web_research_service,
        "task_search_provider",
        lambda: (_ for _ in ()).throw(WebResearchRefusal("provider_disabled")),
    )
    web_disabled = await validate_operation_selection(
        None, tenant_id=7, actor_id=10, operation="web.search", binding=None
    )
    assert web_disabled.status == SelectionStatus.UNAVAILABLE and not web_disabled.runnable

    monkeypatch.setattr(web_research_service, "task_search_provider", lambda: SimpleNamespace(name="global_web"))
    web_ready = await validate_operation_selection(None, tenant_id=7, actor_id=10, operation="web.search", binding=None)
    assert web_ready.status == SelectionStatus.READY and web_ready.runnable and not web_ready.selected

    # Revoking actor authority makes even connectionless operations (`web.search` & `planner.read_calendar`) non-runnable.
    async def deny_auth(_session, _tid, _aid, *, require_source_view=True):
        raise PermissionError("denied")

    monkeypatch.setattr(tr, "_authorize", deny_auth)
    for op in ("web.search", "planner.read_calendar"):
        denied = await validate_operation_selection(None, tenant_id=7, actor_id=10, operation=op, binding=None)
        assert denied.status == SelectionStatus.UNAVAILABLE and not denied.runnable


@pytest.mark.asyncio
async def test_revoked_disk_access_after_selection_blocks_validation_preview_admission_and_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Behavioral end-to-end proof: revoking disk access after selection stops validator, preview/admission, and worker."""
    from app.services import task_execution_plans, task_run_worker

    disk_conn = _make_connection(
        conn_id=901,
        provider_id="yandex_disk",
        auth_method="oauth_token",
        label="Finance Disk",
        config=_disk_policy_config("/finance"),
    )
    _patch_task_resources_boundary(monkeypatch, connections={(7, 10, 901): disk_conn}, secrets={901})
    disk_pin = {
        "kind": "account",
        "digest": WorkspaceAccountPin.from_connection(disk_conn).digest,
        "connection_id": None,
    }
    disk_binding = {
        "name": "finance_dir",
        "resource_id": 901,
        "capability": "yandex_disk.folders.list",
        "path": "/finance",
        "credential_pin": disk_pin,
    }
    plan = parse_execution_plan(
        json.dumps(
            {
                "version": 1,
                "bindings": [disk_binding],
                "steps": [
                    {
                        "name": "list_finance",
                        "operation": "disk.list_folder",
                        "bindings": ["finance_dir"],
                        "parameters": {"max_items": 10},
                    }
                ],
            }
        )
    )
    run = SimpleNamespace(tenant_id=7, principal_id=10, admitted_inputs_encrypted="")
    monkeypatch.setattr(task_execution_plans, "_permits", lambda *_args: True)

    # Initially valid across all three entry points: selection validator, canonical preview/admission, and worker.
    ok = await validate_operation_selection(
        None, tenant_id=7, actor_id=10, operation="disk.list_folder", binding=disk_binding, require_name=True
    )
    assert ok.status == SelectionStatus.READY and ok.selected and ok.runnable
    assert len(await task_execution_plans._validate_resources(None, (7, 10, "owner"), plan)) == 1
    assert len(await task_run_worker._resolve_bindings(None, run, plan, plan.steps[0], {})) == 1

    # Revocation 1: folder policy root changed after selection -> fails closed everywhere.
    disk_conn.config = _disk_policy_config("/other-folder")
    policy_revoked = await validate_operation_selection(
        None, tenant_id=7, actor_id=10, operation="disk.list_folder", binding=disk_binding, require_name=True
    )
    assert policy_revoked.status == SelectionStatus.UNAVAILABLE and not policy_revoked.runnable
    with pytest.raises(ExecutionPlanError, match="^resource_unavailable$"):
        await task_execution_plans._validate_resources(None, (7, 10, "owner"), plan)
    with pytest.raises(task_run_worker.TaskRunStopped, match="^resource_unavailable$"):
        await task_run_worker._resolve_bindings(None, run, plan, plan.steps[0], {})

    # Revocation 2: connection marked reauth -> maps to reauth_required / reauthorization_required everywhere.
    disk_conn.config = _disk_policy_config("/finance")
    disk_conn.state = "reauth"
    reauth_revoked = await validate_operation_selection(
        None, tenant_id=7, actor_id=10, operation="disk.list_folder", binding=disk_binding, require_name=True
    )
    assert reauth_revoked.status == SelectionStatus.REAUTH_REQUIRED and not reauth_revoked.runnable
    with pytest.raises(ExecutionPlanError, match="^reauthorization_required$"):
        await task_execution_plans._validate_resources(None, (7, 10, "owner"), plan)
    with pytest.raises(task_run_worker.TaskRunStopped, match="^reauthorization_required$"):
        await task_run_worker._resolve_bindings(None, run, plan, plan.steps[0], {})

    # Revocation 3: connection deactivated -> fails closed everywhere.
    disk_conn.state = "verified"
    disk_conn.is_active = False
    inactive_revoked = await validate_operation_selection(
        None, tenant_id=7, actor_id=10, operation="disk.list_folder", binding=disk_binding, require_name=True
    )
    assert inactive_revoked.status == SelectionStatus.UNAVAILABLE and not inactive_revoked.runnable
    with pytest.raises(ExecutionPlanError, match="^resource_unavailable$"):
        await task_execution_plans._validate_resources(None, (7, 10, "owner"), plan)
    with pytest.raises(task_run_worker.TaskRunStopped, match="^resource_unavailable$"):
        await task_run_worker._resolve_bindings(None, run, plan, plan.steps[0], {})


@pytest.mark.asyncio
async def test_resolve_task_resource_with_operation_rejects_mismatched_and_write_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disk_conn = _make_connection(
        conn_id=501,
        provider_id="yandex_disk",
        auth_method="oauth_token",
        config=_disk_policy_config("/contracts"),
    )
    _patch_task_resources_boundary(monkeypatch, connections={(7, 10, 501): disk_conn}, secrets={501})
    pin = WorkspaceAccountPin.from_connection(disk_conn)
    sel = ResourceSelection(ResourceKind.DISK_FOLDER, 501, path="/contracts", credential_pin=pin)

    # Valid with matching operation.
    ok = await resolve_task_resource(
        None,
        tenant_id=7,
        actor_id=10,
        capability_id="yandex_disk.folders.list",
        direction=Direction.READ,
        selection=sel,
        operation="disk.list_folder",
    )
    assert isinstance(ok, ScopedResource)

    # Rejected when passed to wrong operation (crm.read).
    wrong = await resolve_task_resource(
        None,
        tenant_id=7,
        actor_id=10,
        capability_id="yandex_disk.folders.list",
        direction=Direction.READ,
        selection=sel,
        operation="crm.read",
    )
    assert wrong == ResolutionIssue.UNAVAILABLE

    # Rejected on unsupported operation.
    unsupported = await resolve_task_resource(
        None,
        tenant_id=7,
        actor_id=10,
        capability_id="yandex_disk.folders.list",
        direction=Direction.READ,
        selection=sel,
        operation="erp.sync",
    )
    assert unsupported == ResolutionIssue.UNSUPPORTED

    # Rejected when write direction requested on read-only operation.
    ro = await resolve_task_resource(
        None,
        tenant_id=7,
        actor_id=10,
        capability_id="yandex_disk.folders.list",
        direction=Direction.WRITE,
        selection=sel,
        operation="disk.list_folder",
    )
    assert ro == ResolutionIssue.READ_ONLY


@pytest.mark.asyncio
async def test_eligible_sources_preserves_web_public_search_and_truncation(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def fake_session_maker():
        class _TruncatedSession:
            async def scalars(self, _query):
                return [
                    _make_connection(
                        conn_id=1000 + idx,
                        provider_id="yandex_disk",
                        auth_method="oauth_token",
                        account_key=f"acct-{idx}@disk.invalid",
                        label=f"Disk {idx}",
                        config=_disk_policy_config(f"/root-{idx}"),
                    )
                    for idx in range(eligibility.MAX_CHOICES + 2)
                ]

        yield _TruncatedSession()

    async def fake_action_actor(_session, _action):
        return (7, 10)

    async def fake_search_choice(_session, _identity):
        return {
            "label": "Global Web Search",
            "operation": "web.search",
            "parameters": {"source": "global_web"},
            "available": True,
            "state": "ready",
        }

    conns = {
        (7, 10, 1000 + idx): _make_connection(
            conn_id=1000 + idx,
            provider_id="yandex_disk",
            auth_method="oauth_token",
            account_key=f"acct-{idx}@disk.invalid",
            label=f"Disk {idx}",
            config=_disk_policy_config(f"/root-{idx}"),
        )
        for idx in range(eligibility.MAX_CHOICES + 2)
    }
    monkeypatch.setattr(eligibility, "async_session_maker", fake_session_maker)
    monkeypatch.setattr(eligibility.task_service, "action_actor", fake_action_actor)
    monkeypatch.setattr(eligibility, "search_choice", fake_search_choice)
    _patch_task_resources_boundary(
        monkeypatch,
        connections=conns,
        secrets={1000 + idx for idx in range(eligibility.MAX_CHOICES + 2)},
    )

    actor = _actor_user(10)
    perms = _grants("planner.task.view", "planner.task.update", "collection.source.view")
    with tenant_scope(7), permission_scope(actor, is_owner=False, member_grants=perms):
        web = await eligibility.eligible_sources("web")
        assert web["public_search"]["operation"] == "web.search"
        assert web["destinations"] == []
        assert web["requires_connection"] is False
        assert web["readiness"] == "ready"
        assert web["next_action"] == "none"

        docs = await eligibility.eligible_sources("documents")
        assert docs["truncated"] is True
        assert len(docs["sources"]) == eligibility.MAX_CHOICES
        assert all(item["selected"] is False for item in docs["sources"])
        assert docs["destinations"] == []


@pytest.mark.asyncio
async def test_vk_service_identity_survives_discovery_preview_and_revision(monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from app.core.config import settings
    from app.services.execution_plan_contracts import parse_preview_plan
    from app.types import PlatformType, SourceType

    source = SimpleNamespace(
        id=201, name="Group", external_id="201", source_type=SourceType.GROUP, params={}, owner_user_id=10
    )
    session = _patch_task_resources_boundary(monkeypatch, sources={(7, 201): source})
    session.execute = AsyncMock(return_value=SimpleNamespace(all=lambda: [(source, PlatformType.VK)]))

    @asynccontextmanager
    async def session_maker():
        yield session

    monkeypatch.setattr(settings, "VK_SERVICE_KEY", "fixture-only")
    monkeypatch.setattr(eligibility, "async_session_maker", session_maker)
    monkeypatch.setattr(eligibility.task_service, "action_actor", AsyncMock(return_value=(7, 10)))
    connections = AsyncMock(
        return_value={"connections": [{"mode": "api", "state": "connected", "selection": {"mode": "api"}}]}
    )
    monkeypatch.setattr(eligibility, "connection_catalog", connections)
    perms = _grants("planner.task.view", "planner.task.update", "collection.source.view")
    with tenant_scope(7), permission_scope(_actor_user(), is_owner=False, member_grants=perms):
        (choice,) = (await eligibility.eligible_sources("social"))["sources"]
    connections.assert_awaited_once_with(tenant_id=7, actor_id=10, canonical_read=True)
    wire = choice["binding"]
    assert wire["credential_pin"]["selection"] == {"mode": "api"}
    preview, expanded = parse_preview_plan(
        json.dumps(
            {
                "social_plan": {
                    "platforms": ["vk"],
                    "source_scope": "selected",
                    "source_ids": [wire["resource_id"]],
                    "vk_access": wire["credential_pin"]["selection"],
                    "window": {"type": "rolling", "days": 7},
                    "trigger": {"type": "once"},
                }
            }
        )
    )
    assert expanded
    revision = parse_execution_plan(preview.model_dump_json())
    check = await validate_operation_selection(
        session,
        tenant_id=7,
        actor_id=10,
        operation=revision.steps[0].operation,
        bindings=revision.bindings,
        require_name=True,
    )
    assert check.runnable and check.selected
    assert check.binding_id == choice["binding_id"] == binding_identity(preview.bindings[0])
    for invalid in ({"mode": "api", "credential_id": 5}, {"mode": "user"}, {"mode": "api", "token": "forged"}):
        with pytest.raises(ValueError):
            binding_identity({**wire, "credential_pin": {"kind": "vk_credential", "selection": invalid}})


_CRM_LISTS = {"bitrix24.contacts.list", "bitrix24.deals.list", "bitrix24.external_tasks.list"}


def test_crm_operation_ports_only_offer_calls_supported_by_the_worker():
    assert {key for key, _, _ in catalog.operation_ports("crm.read")} == _CRM_LISTS
    assert {key for key, _, _ in catalog.operation_ports("crm.read", task_kind=TaskKind.WORK)} == {
        "bitrix24.external_tasks.list"
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    [
        "contacts.list",
        "deals.list",
        "external_tasks.list",
        "contacts.get",
        "deals.get",
        "external_tasks.get",
        "contacts.search",
    ],
)
async def test_crm_task_admission_and_worker_match_reader_arguments(monkeypatch, operation):
    from unittest.mock import AsyncMock

    from app.integrations.bitrix24.crm_read import READ_OPERATIONS
    from app.services import task_execution_plans, task_run_crm, task_run_worker

    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")
    spec = READ_OPERATIONS[operation]
    capability = f"bitrix24.{operation}"
    conn = _make_connection(provider_id="bitrix24", auth_method="oauth2")
    _patch_task_resources_boundary(monkeypatch, connections={(7, 10, conn.id): conn}, secrets={conn.id})
    binding = {
        "name": "crm",
        "capability": capability,
        "resource_id": conn.id,
        "credential_pin": asdict(WorkspaceConnectionPin.from_connection(conn)),
    }
    plan = parse_execution_plan(
        json.dumps(
            {
                "bindings": [binding],
                "steps": [
                    {
                        "name": "read",
                        "operation": "crm.read",
                        "bindings": ["crm"],
                        "parameters": {
                            "connection": conn.id,
                            "entity_kind": spec.kind,
                            "destination": "preview",
                            "dry_run": True,
                        },
                    }
                ],
            }
        )
    )
    # Connector callers with their own entity_id or query retain access to all seven reads.
    resource = await resolve_task_resource(
        None,
        tenant_id=7,
        actor_id=10,
        capability_id=capability,
        direction=Direction.READ,
        selection=plan.bindings[0].selection(),
    )
    assert isinstance(resource, ScopedResource)
    check = await validate_operation_selection(None, tenant_id=7, actor_id=10, operation="crm.read", binding=binding)
    context = SimpleNamespace(tenant_id=7, principal_id=10, plan=plan)
    step = plan.steps[0]
    if capability not in _CRM_LISTS:
        assert not check.runnable and not check.selected and check.resource is None
        with pytest.raises(ExecutionPlanError, match="^resource_unavailable$"):
            await task_execution_plans._validate_resources(None, (7, 10, "owner"), plan)
        with pytest.raises(task_run_worker.TaskRunStopped, match="^resource_unavailable$"):
            await task_run_worker._resolve_bindings(None, context, plan, step, {})
        return
    assert check.runnable and check.resource == resource
    assert await task_execution_plans._validate_resources(None, (7, 10, "owner"), plan) == (resource,)
    resources = await task_run_worker._resolve_bindings(None, context, plan, step, {})
    assert tuple(resources) == (resource,)
    rows = [{"ID": "17"}]
    call = AsyncMock(return_value={"result": {"tasks": rows} if spec.kind == "external_task" else rows})
    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", call)
    result = await task_run_crm.read_crm(None, context, step, {}, resources)
    call.assert_awaited_once()
    assert call.await_args.kwargs["method_name"] == spec.method
    assert call.await_args.kwargs["connection_id"] == conn.id
    assert result.count == 1 and result.output[0]["status"] == "done"
