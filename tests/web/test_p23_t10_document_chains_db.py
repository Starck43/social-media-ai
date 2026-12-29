"""Real PostgreSQL integration tests for P23-T10 document chains projection.

Exercises T06 read contract (`task_run_service.results(..., include_provenance=True)`),
CRM artifact verification (`visible_crm_results`), cross-tenant isolation, revoked access
suppression, deleted evidence handling, process dependency separation, and pagination
on isolated `test_schema`.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy import delete, text, update

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.file_workspace.yandex_disk import DiskItem, DiskPage
from app.integrations.task_resources import WorkspaceConnectionPin
from app.jobs.dispatcher import _execute_claimed
from app.models import FileCatalogObject, UnifiedMessage, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.file_catalog_manager import FileCatalogManager
from app.models.managers.job_manager import JobManager
from app.models.planner import Task, TaskRun
from app.services import task_run_crm, task_run_operations
from app.services.knowledge.document_chains import _collect_run_evidence, load_document_chains
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.dependencies import DependencyChange, DependencyEdit, dependency_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.utils.crypto import encrypt_secret
from tests.jobs.test_p22_t03_execution_plan_db import _connection
from tests.jobs.test_p22_t28_disk_folder_db import (
    _disk_connection,
    _disk_plan_payload,
    _patch_disk_transports,
    _yandex_json,
)
from tests.shared.execution_plan_payloads import mail_plan

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _admit_and_run(workspace, plan: dict, *, title: str, request_key: str):
    with workspace.scope():
        task = await task_service.create(CreateTask(title=title))
        ref = await execution_plan_service.publish(task.id, task.version, json.dumps(plan))
        receipt = await task_run_service.admit_manual(
            task.id,
            expected_revision=ref.revision,
            request_key=request_key,
        )
    job = await JobManager.claim_job(receipt.job_id)
    assert job is not None
    status = (await _execute_claimed(job))["status"]
    assert status == "done"
    return task, ref, receipt


async def _seed_crm_connection(workspace):
    async with async_session_maker() as session, session.begin():
        conn = WorkspaceConnection(
            tenant_id=workspace.tenants[0].id,
            owner_user_id=workspace.user.id,
            platform="bitrix24",
            provider_id="bitrix24",
            auth_method="oauth_token",
            schema_version=CATALOG_VERSION,
            label="Synthetic Bitrix24 CRM",
            account_key="crm.p23t10.example.invalid",
            config={"domain": "crm.p23t10.example.invalid"},
            state="verified",
            is_active=True,
        )
        session.add(conn)
        await session.flush()
        session.add(
            WorkspaceConnectionSecret(
                connection_id=conn.id,
                secret_encrypted=encrypt_secret('{"access_token":"synthetic-crm-token"}'),
            )
        )
        return conn.id, WorkspaceConnectionPin.from_connection(conn).digest


def _patch_mail_imap(monkeypatch, messages: list[tuple[int, str, str]]):
    """Patch only the external IMAP transport boundary."""

    def connect(provider, login, password):
        assert password == "synthetic"
        client = MagicMock()
        client.select.return_value = "OK", []
        client.untagged_responses = {"UIDVALIDITY": [b"42"]}

        def uid(command, arg, *args):
            if command == "SEARCH":
                return "OK", [" ".join(str(uid_num) for uid_num, _, _ in messages).encode()]
            assert command == "FETCH"
            wanted = {int(v) for v in arg.split(",")}
            rows = []
            for uid_num, subject, msg_id in messages:
                if uid_num in wanted:
                    raw = (
                        f"From: Partner <billing@example.invalid>\r\n"
                        f"To: Owner <synthetic@example.invalid>\r\n"
                        f"Subject: {subject}\r\n"
                        f"Message-ID: {msg_id}\r\n"
                        f"Date: Mon, 28 Dec 2026 09:00:00 +0000\r\n"
                    ).encode("utf-8")
                    rows.append((f"1 (UID {uid_num})".encode(), raw))
            return "OK", rows

        client.uid.side_effect = uid
        return client

    monkeypatch.setattr(task_run_operations, "_open_pinned_imap_client", connect)


def _patch_crm_deals(monkeypatch, deals: list[dict]):
    """Patch only the external Bitrix24 API boundary so real CrmReader/CrmPage run."""
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")

    async def fake_call(*, tenant_id, actor_id, connection_id, method_name, params=None, session=None):
        assert method_name == "crm.deal.list"
        assert connection_id > 0
        return {"result": list(deals)}

    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", fake_call)


async def _setup_three_source_transaction(workspace, monkeypatch):
    """Run 3 independent canonical tasks (mail, CRM, cloud disk) through real execution."""
    # 1. Mail connection + run with invoice v1, invoice v2, opaque mail, and incomplete tx
    mail_cid, mail_pin = await _connection(workspace)
    async with async_session_maker() as session, session.begin():
        await session.execute(
            update(WorkspaceConnectionSecret)
            .where(WorkspaceConnectionSecret.connection_id == mail_cid)
            .values(secret_encrypted=encrypt_secret("synthetic"))
        )
    _patch_mail_imap(
        monkeypatch,
        [
            (1, "Invoice INV-2026-014 deal #4821 v1", "<inv-4821-v1@example.invalid>"),
            (2, "Invoice INV-2026-014 deal #4821 v2", "<inv-4821-v2@example.invalid>"),
            (3, "Weekly coffee sync", "<opaque-msg@example.invalid>"),
            (4, "Invoice INV-2026-900 deal #9001 v1", "<inv-9001-v1@example.invalid>"),
        ],
    )
    m_plan = mail_plan(mail_cid, mail_pin)
    mail_task, mail_ref, mail_receipt = await _admit_and_run(
        workspace, m_plan, title="Mail invoices run", request_key="p23t10-mail-1"
    )
    # Repeat exact same mail run to verify deduplication in real DB
    with workspace.scope():
        mail_repeat = await task_run_service.admit_manual(
            mail_task.id, expected_revision=mail_ref.revision, request_key="p23t10-mail-repeat"
        )
    repeat_job = await JobManager.claim_job(mail_repeat.job_id)
    assert repeat_job is not None
    assert (await _execute_claimed(repeat_job))["status"] == "done"

    # 2. CRM deal connection + run
    crm_cid, crm_pin = await _seed_crm_connection(workspace)
    _patch_crm_deals(
        monkeypatch,
        [
            {
                "ID": "4821",
                "STAGE_ID": "PREPAYMENT_INVOICE",
                "CURRENCY_ID": "RUB",
                "CLOSED": "N",
                "DATE_MODIFY": "2026-12-28T09:10:00+00:00",
            }
        ],
    )
    crm_plan = {
        "version": 1,
        "bindings": [
            {
                "name": "crm_main",
                "resource_id": crm_cid,
                "capability": "bitrix24.deals.list",
                "path": None,
                "credential_pin": {"kind": "connection", "digest": crm_pin},
            }
        ],
        "steps": [
            {
                "name": "crm_read",
                "operation": "crm.read",
                "bindings": ["crm_main"],
                "parameters": {
                    "connection": crm_cid,
                    "entity_kind": "deal",
                    "destination": "preview",
                    "dry_run": True,
                },
            }
        ],
    }
    crm_task, _, crm_receipt = await _admit_and_run(
        workspace, crm_plan, title="CRM deals run", request_key="p23t10-crm-1"
    )

    # 3. Cloud disk connection + run with act v1, act v2, and opaque file-001.bin
    disk_cid, disk_pin = await _disk_connection(workspace, provider="yandex_disk")
    disk_plan = _disk_plan_payload(
        [
            {
                "name": "acts",
                "capability": "yandex_disk.folders.list",
                "resource_id": disk_cid,
                "path": "/work/acts",
                "workspace_account": disk_pin,
            }
        ],
        max_items=50,
    )

    def yandex_handler(request):
        folder = request.url.params["path"].removeprefix("disk:")
        names = ("act_INV-2026-014_v1.pdf", "act_INV-2026-014_v2.pdf", "file-001.bin")
        return httpx.Response(200, json=_yandex_json(folder, names, offset=0))

    client = _patch_disk_transports(monkeypatch, yandex_handler=yandex_handler)
    try:
        disk_task, _, disk_receipt = await _admit_and_run(
            workspace, disk_plan, title="Disk acts run", request_key="p23t10-disk-1"
        )
    finally:
        await client.aclose()

    return {
        "mail_cid": mail_cid,
        "crm_cid": crm_cid,
        "disk_cid": disk_cid,
        "mail_task": mail_task,
        "crm_task": crm_task,
        "disk_task": disk_task,
        "mail_receipt": mail_receipt,
        "mail_repeat": mail_repeat,
        "crm_receipt": crm_receipt,
        "disk_receipt": disk_receipt,
    }


async def test_connected_disk_without_agent_results_produces_zero_rows(workspace):
    """Connecting a disk and even cataloging files without an agent TaskRun produces zero rows."""
    disk_cid, _ = await _disk_connection(workspace, provider="yandex_disk")
    catalog = FileCatalogManager()
    with workspace.scope():
        ticket = await catalog.begin_page(
            tenant_id=workspace.tenants[0].id,
            actor_id=workspace.user.id,
            connection_id=disk_cid,
            folder="/work",
        )
        await catalog.admit_page(
            tenant_id=workspace.tenants[0].id,
            actor_id=workspace.user.id,
            connection_id=disk_cid,
            ticket=ticket,
            page=DiskPage(
                items=(
                    DiskItem(
                        name="act_INV-2026-014_v1.pdf",
                        path="disk:/work/act_INV-2026-014_v1.pdf",
                        kind="file",
                    ),
                ),
                next_offset=None,
                truncated=False,
            ),
        )
        result = await load_document_chains(boundary="cloud", page=1, page_size=10)
    assert result["items"] == []
    assert result["total_items"] == 0


async def test_multi_run_reconciliation_revisions_dedup_gaps_dependencies_and_pagination(workspace, monkeypatch):
    """Reconciles mail + CRM + disk across runs via T06, deduplicates repeats, keeps revisions, respects pagination."""
    env = await _setup_three_source_transaction(workspace, monkeypatch)

    # Add an unrelated task dependency between disk_task and mail_task to confirm process dependencies stay distinct.
    with workspace.scope():
        fresh_disk_task = await task_service.get(env["disk_task"].id)
        fresh_mail_task = await task_service.get(env["mail_task"].id)
        await dependency_service.apply(
            DependencyEdit(
                expected_versions={
                    fresh_disk_task.id: fresh_disk_task.version,
                    fresh_mail_task.id: fresh_mail_task.version,
                },
                changes=[
                    DependencyChange(
                        operation="add",
                        successor_id=fresh_disk_task.id,
                        predecessor_id=fresh_mail_task.id,
                        requires="success",
                    )
                ],
            )
        )
        page_all = await load_document_chains(boundary="cloud", page=1, page_size=10)

    # Exactly 2 transaction chains: complete deal:4821 and incomplete deal:9001 (opaque mail & file excluded).
    assert page_all["total_items"] == 2
    by_key = {item["chain_key"]: item for item in page_all["items"]}
    assert set(by_key.keys()) == {"deal:4821", "deal:9001"}

    complete = by_key["deal:4821"]
    assert complete["status"] == "complete"
    assert complete["missing_documents"] == []
    assert complete["process_dependencies_used"] is False
    assert [i["known_version"] for i in complete["slots"]["invoice"]] == ["v1", "v2"]
    assert all(i["repeat_count"] == 2 for i in complete["slots"]["invoice"])
    assert len(complete["slots"]["deal"]) == 1
    assert complete["slots"]["deal"][0]["task_id"] == env["crm_task"].id
    assert [a["known_version"] for a in complete["slots"]["act"]] == ["v1", "v2"]
    assert all(a["task_id"] == env["disk_task"].id for a in complete["slots"]["act"])

    incomplete = by_key["deal:9001"]
    assert incomplete["status"] == "incomplete"
    assert {gap["role"] for gap in incomplete["missing_documents"]} == {"deal", "act"}
    assert incomplete["slots"]["deal"] == [] and incomplete["slots"]["act"] == []

    # Server-side pagination check
    with workspace.scope():
        p1 = await load_document_chains(boundary="cloud", page=1, page_size=1)
        p2 = await load_document_chains(boundary="cloud", page=2, page_size=1)
    assert p1["total_pages"] == 2 and len(p1["items"]) == 1 and p1["has_next"] is True
    assert p2["page"] == 2 and len(p2["items"]) == 1 and p2["has_prev"] is True
    assert p1["items"][0]["chain_key"] != p2["items"][0]["chain_key"]


async def test_revoked_access_suppresses_inaccessible_details(workspace, monkeypatch):
    """Revoking disk policy, mail folder, and CRM connection fail-closes each source without leaks."""
    env = await _setup_three_source_transaction(workspace, monkeypatch)

    # 1. Revoke disk policy -> cloud acts suppressed cleanly, act becomes gap.
    async with async_session_maker() as session, session.begin():
        disk_conn = await session.get(WorkspaceConnection, env["disk_cid"])
        disk_conn.config = {
            "file_policy": {
                "version": 1,
                "root": "disk:/work",
                "restrictions": [{"path": "disk:/work/acts", "deny": ["list"]}],
            }
        }
    with workspace.scope():
        after_disk_revoke = await load_document_chains(boundary="cloud", page=1, page_size=10)
    serialized = json.dumps(after_disk_revoke, ensure_ascii=False)
    assert "act_INV-2026-014" not in serialized
    deal_chain = next(c for c in after_disk_revoke["items"] if c["chain_key"] == "deal:4821")
    assert deal_chain["slots"]["act"] == []
    assert any(gap["role"] == "act" for gap in deal_chain["missing_documents"])

    # 2. Revoke mail folder -> mail invoices suppressed cleanly without leaking subject.
    async with async_session_maker() as session, session.begin():
        await session.execute(
            update(WorkspaceConnection)
            .where(WorkspaceConnection.id == env["mail_cid"])
            .values(config={"imap_folders": ["Archive"]})
        )
    with workspace.scope():
        after_mail_revoke = await load_document_chains(boundary="cloud", page=1, page_size=10)
    serialized_mail = json.dumps(after_mail_revoke, ensure_ascii=False)
    assert "INV-2026-014" not in serialized_mail
    assert "INV-2026-900" not in serialized_mail
    assert [c["chain_key"] for c in after_mail_revoke["items"]] == ["deal:4821"]
    assert after_mail_revoke["items"][0]["slots"]["invoice"] == []

    # 3. Revoke CRM connection -> all sources revoked -> zero chains remain.
    async with async_session_maker() as session, session.begin():
        crm_conn = await session.get(WorkspaceConnection, env["crm_cid"])
        crm_conn.is_active = False
    with workspace.scope():
        after_all_revoke = await load_document_chains(boundary="cloud", page=1, page_size=10)
    assert after_all_revoke["items"] == []
    assert after_all_revoke["total_items"] == 0


async def test_cross_tenant_and_non_owner_isolation(workspace, monkeypatch):
    """Tenant B and unauthorized viewers in Tenant A never see Tenant A's document chains."""
    await _setup_three_source_transaction(workspace, monkeypatch)

    # Tenant B (index=1) sees zero chains
    with workspace.scope(index=1):
        foreign = await load_document_chains(boundary="cloud", page=1, page_size=10)
    assert foreign["items"] == [] and foreign["total_items"] == 0

    # Other user (viewer role in Tenant A) cannot see private tasks or owner's connections
    with (
        tenant_scope(workspace.tenants[0].id),
        permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")),
    ):
        other_view = await load_document_chains(boundary="cloud", page=1, page_size=10)
    assert other_view["items"] == [] and other_view["total_items"] == 0


async def test_deleted_evidence_and_pruned_run_handled_cleanly(workspace, monkeypatch):
    """Deleted catalog objects, hidden messages, and expired runs fail closed without errors."""
    env = await _setup_three_source_transaction(workspace, monkeypatch)

    async with async_session_maker() as session, session.begin():
        # Delete all catalog objects for disk connection
        await session.execute(delete(FileCatalogObject).where(FileCatalogObject.connection_id == env["disk_cid"]))
        # Hide all unified messages for mail connection
        await session.execute(
            update(UnifiedMessage).where(UnifiedMessage.connection_id == env["mail_cid"]).values(is_hidden=True)
        )
        # Expire CRM run admitted snapshot (simulating pruned run retention)
        await session.execute(
            update(TaskRun).where(TaskRun.id == env["crm_receipt"].run_id).values(admitted_inputs_encrypted="")
        )

    with workspace.scope():
        after_delete = await load_document_chains(boundary="cloud", page=1, page_size=10)
    assert after_delete["items"] == []
    assert after_delete["total_items"] == 0


async def test_active_disk_losing_verification_hides_previously_authorized_files(workspace, monkeypatch):
    env = await _setup_three_source_transaction(workspace, monkeypatch)
    with workspace.scope():
        async with async_session_maker() as session:
            run = await session.get(TaskRun, env["disk_receipt"].run_id)
            payload = await task_run_service.results(run.id, include_provenance=True, session=session)
            assert payload["provenance"]["files"]
            cached = await session.get(WorkspaceConnection, env["disk_cid"])
            assert cached.is_active and cached.state == "verified"

            async def collect():
                return await _collect_run_evidence(
                    session,
                    tenant_id=run.tenant_id,
                    actor_id=workspace.user.id,
                    task_id=run.task_id,
                    task_title="Disk acts run",
                    run_id=run.id,
                    run_revision=run.revision,
                    run_effective_at=run.effective_at,
                    result=payload,
                    allowed_boundaries=("cloud",),
                )

            assert await collect()
            # Release the resource read lock. The session keeps loaded rows across commit.
            await session.commit()
            # The old provenance and the identity map both predate revocation.
            async with async_session_maker() as writer, writer.begin():
                await writer.execute(text("SET LOCAL lock_timeout = '5s'"))
                disk = await writer.get(WorkspaceConnection, env["disk_cid"])
                disk.state = "unverified"
                assert disk.is_active
            assert await collect() == []

        visible = await load_document_chains()
    assert "act_INV-2026-014" not in json.dumps(visible, ensure_ascii=False)
    deal = next(c for c in visible["items"] if c["chain_key"] == "deal:4821")
    assert deal["slots"]["invoice"] and deal["slots"]["deal"] and not deal["slots"]["act"]


async def test_history_window_excludes_private_foreign_and_pruned_runs(workspace, monkeypatch):
    env = await _setup_three_source_transaction(workspace, monkeypatch)
    with workspace.scope():
        limited = await load_document_chains(max_runs=3)
        assert limited["history_truncated"] is True and limited["history_limit"] == 3
    with workspace.scope(index=1):
        assert (await load_document_chains(max_runs=1))["history_truncated"] is False

    # Only the two mail runs become visible to the viewer. One has expired.
    async with async_session_maker() as session, session.begin():
        await session.execute(update(Task).where(Task.id == env["mail_task"].id).values(visibility="workspace"))
        await session.execute(
            update(TaskRun).where(TaskRun.id == env["mail_repeat"].run_id).values(admitted_inputs_encrypted="")
        )
    with (
        tenant_scope(workspace.tenants[0].id),
        permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")),
    ):
        result = await load_document_chains(max_runs=1)
    assert result["items"] == []
    assert result["history_truncated"] is False
