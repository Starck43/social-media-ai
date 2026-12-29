"""P23-T02: Real PostgreSQL access, revocation, and surface parity checks for operation resource compatibility."""

from __future__ import annotations

import asyncio
import json

import pytest
from httpx import ASGITransport, AsyncClient

from app.agent.toolset import work_tasks as tool
from app.core.database import async_session_maker
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.catalog.task_capabilities import Direction
from app.integrations.task_resources import SelectionStatus, validate_operation_selection
from app.main import create_application
from app.models import Source
from app.models.integrations.connection import WorkspaceConnection, WorkspaceConnectionSecret
from app.services.file_workspace.connections import create_mailru_connection
from app.services.task_source_eligibility import eligible_operation_resources, eligible_sources
from cli.commands import work_tasks as cli
from tests.shared.web_session import access_token, session_cookie
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _two_folder_mail_connection(workspace) -> int:
    async with async_session_maker() as session, session.begin():
        connection = WorkspaceConnection(
            tenant_id=workspace.tenants[0].id,
            owner_user_id=workspace.user.id,
            platform="mailru_mail",
            provider_id="mailru_mail",
            auth_method="app_password",
            schema_version=CATALOG_VERSION,
            label="Hidden Legal Mailbox",
            account_key="hidden-legal@example.invalid",
            config={"imap_folders": ["INBOX", "Archive"]},
            is_active=True,
            state="verified",
        )
        session.add(connection)
        await session.flush()
        session.add(WorkspaceConnectionSecret(connection_id=connection.id, secret_encrypted="synthetic-mail-secret"))
        return connection.id


async def test_two_mail_folders_distinct_identities_and_revocation_in_db(workspace):
    require_isolated_schema()
    conn_id = await _two_folder_mail_connection(workspace)
    tenant_id = workspace.tenants[0].id
    actor_id = workspace.user.id

    with workspace.scope():
        discovery = await eligible_sources("mail")
        assert discovery["destinations"] == []
        assert len(discovery["sources"]) == 2
        by_path = {item["binding"]["path"]: item for item in discovery["sources"]}
        assert set(by_path) == {"INBOX", "Archive"}
        assert by_path["INBOX"]["selected"] is False
        assert by_path["Archive"]["selected"] is False
        assert by_path["INBOX"]["binding_id"] != by_path["Archive"]["binding_id"]
        (mail_op,) = discovery["operations"]
        assert mail_op["operation"] == "mail.read_headers"
        assert mail_op["selected"] is False
        assert mail_op["destinations"] == []
        assert mail_op["next_action"] == "select_resource"

        async with async_session_maker() as session:
            # Missing selection even when folders are eligible.
            missing = await validate_operation_selection(
                session, tenant_id=tenant_id, actor_id=actor_id, operation="mail.read_headers", binding=None
            )
            assert missing.status == SelectionStatus.MISSING_REQUIRED_INPUT
            assert not missing.selected and not missing.runnable

            # Both folders validate with distinct binding identities.
            inbox_ok = await validate_operation_selection(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                operation="mail.read_headers",
                binding=by_path["INBOX"]["binding"],
            )
            archive_ok = await validate_operation_selection(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                operation="mail.read_headers",
                binding=by_path["Archive"]["binding"],
            )
            assert inbox_ok.status == archive_ok.status == SelectionStatus.READY
            assert inbox_ok.selected and archive_ok.selected
            assert inbox_ok.runnable and archive_ok.runnable
            assert inbox_ok.binding_id == by_path["INBOX"]["binding_id"]
            assert archive_ok.binding_id == by_path["Archive"]["binding_id"]
            assert inbox_ok.binding_id != archive_ok.binding_id

            # Wrong operation & write direction fail closed.
            wrong_op = await validate_operation_selection(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                operation="disk.list_folder",
                binding=by_path["INBOX"]["binding"],
            )
            assert wrong_op.status == SelectionStatus.UNAVAILABLE and not wrong_op.runnable

            write_try = await validate_operation_selection(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                operation="mail.read_headers",
                direction=Direction.WRITE,
                binding=by_path["INBOX"]["binding"],
            )
            assert write_try.status == SelectionStatus.READ_ONLY and not write_try.runnable

            # Forged binding fails closed.
            forged = await validate_operation_selection(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                operation="mail.read_headers",
                binding={**by_path["INBOX"]["binding"], "path": "SecretFolder"},
            )
            assert not forged.runnable and not forged.selected

    # Cross-tenant check fails closed without revealing hidden account details.
    with workspace.scope(1):
        async with async_session_maker() as session:
            cross = await validate_operation_selection(
                session,
                tenant_id=workspace.tenants[1].id,
                actor_id=workspace.user.id,
                operation="mail.read_headers",
                binding=by_path["INBOX"]["binding"],
            )
            assert cross.status == SelectionStatus.UNAVAILABLE and not cross.runnable
            blob = json.dumps(cross.to_dict(), ensure_ascii=False)
            assert "Hidden Legal Mailbox" not in blob
            assert "hidden-legal@example.invalid" not in blob

    # Mark connection reauth -> discovery and validation both report safe reauth_required without leaks.
    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            row = await session.get(WorkspaceConnection, conn_id)
            row.state = "reauth"

        reauth_discovery = await eligible_sources("mail")
        assert reauth_discovery["sources"] == []
        assert reauth_discovery["operations"][0]["readiness"] == "reauth_required"
        assert reauth_discovery["operations"][0]["next_action"] == "reconnect_account"
        reauth_blob = json.dumps(reauth_discovery, ensure_ascii=False)
        assert "Hidden Legal Mailbox" not in reauth_blob
        assert "hidden-legal@example.invalid" not in reauth_blob
        assert "synthetic-mail-secret" not in reauth_blob

        async with async_session_maker() as session:
            reauth_check = await validate_operation_selection(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                operation="mail.read_headers",
                binding=by_path["INBOX"]["binding"],
            )
            assert reauth_check.status == SelectionStatus.REAUTH_REQUIRED
            assert not reauth_check.selected and not reauth_check.runnable
            assert "Hidden Legal Mailbox" not in json.dumps(reauth_check.to_dict(), ensure_ascii=False)


async def test_sole_disk_folder_is_not_selected_and_surfaces_agree_without_consumer_patches(
    workspace, monkeypatch, capsys
):
    require_isolated_schema()
    tenant_id = workspace.tenants[0].id
    actor_id = workspace.user.id

    with workspace.scope():
        await create_mailru_connection(
            tenant_id=tenant_id,
            actor_id=actor_id,
            root="/contracts",
            secret='["user@mail.ru","synthetic-disk-secret"]',
        )
        expected = await tool.work_task_sources("documents")
        assert len(expected["sources"]) == 1
        choice = expected["sources"][0]
        assert choice["selected"] is False
        assert expected["destinations"] == []
        assert expected["operations"][0]["selected"] is False
        assert expected["operations"][0]["next_action"] == "select_resource"
        assert "synthetic-disk-secret" not in repr(expected)

        # Contact count (crm.read) never offers the connected disk.
        crm_op = await eligible_operation_resources("crm.read")
        assert all(item["resource_kind"] != "disk_folder" for item in crm_op["sources"])
        assert crm_op["destinations"] == []

        async with async_session_maker() as session:
            # Sole eligible folder is NOT selected when binding is omitted.
            unselected = await validate_operation_selection(
                session, tenant_id=tenant_id, actor_id=actor_id, operation="disk.list_folder", binding=None
            )
            assert unselected.status == SelectionStatus.MISSING_REQUIRED_INPUT and not unselected.runnable

            # Explicit binding validates.
            selected = await validate_operation_selection(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                operation="disk.list_folder",
                binding=choice["binding"],
            )
            assert selected.status == SelectionStatus.READY and selected.selected and selected.runnable
            assert selected.binding_id == choice["binding_id"]

    # Web, API, CLI, and agent return the exact same discovery projection.
    app = create_application()
    headers = {"Authorization": "Bearer " + access_token(workspace.user), "X-Tenant-Id": str(tenant_id)}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        api = await client.get("/api/v2/tasks/eligible-sources?task_kind=documents", headers=headers)
        client.cookies.set("session", session_cookie(workspace.user, tenant_id), domain="testserver.local")
        web = await client.get("/web/tasks/eligible-sources?task_kind=documents")
        assert api.status_code == web.status_code == 200
        assert api.json() == web.json() == expected

    monkeypatch.setitem(cli._SCOPE, "tenant", str(tenant_id))
    monkeypatch.setitem(cli._SCOPE, "user", str(actor_id))
    capsys.readouterr()
    await asyncio.to_thread(cli.sources_cmd, "documents")
    assert json.loads(capsys.readouterr().out) == expected


async def test_social_selection_and_post_selection_revocation_in_db(workspace, vk_sources):
    require_isolated_schema()
    own, _foreign = vk_sources
    tenant_id = workspace.tenants[0].id
    actor_id = workspace.user.id

    with workspace.scope():
        discovery = await eligible_sources("social")
        assert discovery["destinations"] == []
        assert [row["binding"]["resource_id"] for row in discovery["sources"]] == [own]
        choice = discovery["sources"][0]
        assert choice["selected"] is False

        async with async_session_maker() as session:
            valid = await validate_operation_selection(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                operation="social.collect",
                binding=choice["binding"],
            )
            assert valid.status == SelectionStatus.READY and valid.selected and valid.runnable
            assert valid.binding_id == choice["binding_id"]

        # Revoke source after selection -> no longer runnable.
        async with async_session_maker() as session, session.begin():
            (await session.get(Source, own)).is_active = False

        async with async_session_maker() as session:
            revoked = await validate_operation_selection(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                operation="social.collect",
                binding=choice["binding"],
            )
            assert revoked.status == SelectionStatus.UNAVAILABLE
            assert not revoked.selected and not revoked.runnable


async def test_revoked_disk_access_after_selection_and_crm_gate_in_db(workspace, monkeypatch):
    """Real PostgreSQL proof: revoking disk access after publish stops validation, preview, and admission; CRM gate enforced."""
    from app.integrations.catalog import CATALOG_VERSION
    from app.integrations.task_resource_pins import WorkspaceConnectionPin
    from app.models.integrations.connection import WorkspaceConnectionSecret
    from app.services.execution_plan_contracts import ExecutionPlanError
    from app.services.planner.canonical_tasks import CreateTask, task_service
    from app.services.task_execution_plans import execution_plan_service
    from app.utils.crypto import encrypt_secret

    require_isolated_schema()
    tenant_id = workspace.tenants[0].id
    actor_id = workspace.user.id

    with workspace.scope():
        disk_conn_id = (
            await create_mailru_connection(
                tenant_id=tenant_id,
                actor_id=actor_id,
                root="/contracts",
                secret='["user@mail.ru","synthetic-disk-secret"]',
            )
        )["id"]
        discovery = await eligible_sources("documents")
        assert len(discovery["sources"]) == 1
        choice = discovery["sources"][0]
        card = await task_service.create(CreateTask(title="Disk revocation DB check"))
        disk_plan = {
            "version": 1,
            "bindings": [{"name": "contracts", **choice["binding"]}],
            "steps": [
                {
                    "name": "list_contracts",
                    "operation": "disk.list_folder",
                    "bindings": ["contracts"],
                    "parameters": {"max_items": 10},
                }
            ],
        }
        raw_disk_plan = json.dumps(disk_plan)
        preview = await execution_plan_service.preview(card.id, raw_disk_plan)
        assert preview["runnable"] is True
        published = await execution_plan_service.publish(card.id, card.version, raw_disk_plan)
        admitted = await execution_plan_service.load_for_admission(card.id, published.revision)
        assert len(admitted.resources) == 1

        # Revoke disk folder root in PostgreSQL -> validator, preview, and admission all fail closed.
        async with async_session_maker() as session, session.begin():
            row = await session.get(WorkspaceConnection, disk_conn_id)
            row.config = {**(row.config or {}), "file_policy": {"version": 1, "root": "/other", "restrictions": []}}

        async with async_session_maker() as session:
            revoked_root = await validate_operation_selection(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                operation="disk.list_folder",
                binding={"name": "contracts", **choice["binding"]},
                require_name=True,
            )
            assert revoked_root.status == SelectionStatus.UNAVAILABLE and not revoked_root.runnable

        with pytest.raises(ExecutionPlanError, match="resource_unavailable"):
            await execution_plan_service.preview(card.id, raw_disk_plan)
        with pytest.raises(ExecutionPlanError, match="resource_unavailable"):
            await execution_plan_service.load_for_admission(card.id, published.revision)

        # Restore policy root and mark connection reauth -> reauth_required / reauthorization_required.
        async with async_session_maker() as session, session.begin():
            row = await session.get(WorkspaceConnection, disk_conn_id)
            row.config = {**(row.config or {}), "file_policy": {"version": 1, "root": "/contracts", "restrictions": []}}
            row.state = "reauth"

        with pytest.raises(ExecutionPlanError, match="reauthorization_required"):
            await execution_plan_service.load_for_admission(card.id, published.revision)

        # CRM release gate closed vs open on a verified Bitrix24 connection in PostgreSQL.
        async with async_session_maker() as session, session.begin():
            crm_row = WorkspaceConnection(
                tenant_id=tenant_id,
                owner_user_id=actor_id,
                platform="bitrix24",
                provider_id="bitrix24",
                auth_method="oauth_token",
                schema_version=CATALOG_VERSION,
                label="Synthetic CRM",
                account_key="crm.synthetic.invalid",
                config={"domain": "crm.synthetic.invalid"},
                state="verified",
                is_active=True,
            )
            session.add(crm_row)
            await session.flush()
            session.add(
                WorkspaceConnectionSecret(
                    connection_id=crm_row.id,
                    secret_encrypted=encrypt_secret('{"access_token":"synthetic-crm-secret"}'),
                )
            )
            crm_conn_id = crm_row.id
            crm_pin = WorkspaceConnectionPin.from_connection(crm_row)

        crm_binding = {
            "name": "crm_main",
            "resource_id": crm_conn_id,
            "capability": "bitrix24.contacts.list",
            "path": None,
            "credential_pin": {"kind": "connection", "digest": crm_pin.digest},
        }
        crm_plan_raw = json.dumps(
            {
                "version": 1,
                "bindings": [crm_binding],
                "steps": [
                    {
                        "name": "crm_read",
                        "operation": "crm.read",
                        "bindings": ["crm_main"],
                        "parameters": {
                            "connection": crm_conn_id,
                            "entity_kind": "contact",
                            "destination": "preview",
                            "dry_run": True,
                        },
                    }
                ],
            }
        )
        crm_card = await task_service.create(CreateTask(title="CRM gate DB check"))

        monkeypatch.setenv("CRM_READ_RELEASED", "0")
        crm_disc_closed = await eligible_sources("crm")
        assert crm_disc_closed["sources"] == []
        assert crm_disc_closed["readiness"] == "unavailable"
        async with async_session_maker() as session:
            crm_sel_closed = await validate_operation_selection(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                operation="crm.read",
                binding=crm_binding,
                require_name=True,
            )
            assert crm_sel_closed.status == SelectionStatus.UNAVAILABLE and not crm_sel_closed.runnable
        with pytest.raises(ExecutionPlanError, match="resource_unavailable"):
            await execution_plan_service.preview(crm_card.id, crm_plan_raw)

        monkeypatch.setenv("CRM_READ_RELEASED", "1")
        crm_disc_open = await eligible_sources("crm")
        assert any(item["binding"]["resource_id"] == crm_conn_id for item in crm_disc_open["sources"])
        crm_preview_open = await execution_plan_service.preview(crm_card.id, crm_plan_raw)
        assert crm_preview_open["runnable"] is True
