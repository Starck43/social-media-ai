"""Real PostgreSQL (test_schema) end-to-end tests for P22-T92 entry points."""

from __future__ import annotations

import re
import secrets
from datetime import datetime, timezone

import httpx
import pytest
from bs4 import BeautifulSoup
from sqlalchemy import select, update

from app.agent.toolset.document_entries import (
    documents_entry_run,
    documents_entry_sources,
    documents_entry_task_result,
)
from app.api.v1.endpoints.documents import (
    delete_entry_task_link,
    execute_entry_operation,
    get_entry_sources,
    get_entry_task_result,
)
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.hashing import get_password_hash
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.main import create_application
from app.models import (
    DocumentRevision,
    FileCatalogObject,
    KnowledgeDocument,
    KnowledgeSnippet,
    Task,
    User,
)
from app.services.knowledge.documents import DocumentUnavailable, compute_content_hash
from app.services.knowledge.task_entry import (
    EntryRunRequest,
    list_entry_sources,
    read_entry_task_result,
    run_entry_operation,
    unlink_entry_task,
)
from app.services.planner.tasks import PlannerUnavailable
from app.services.workspace.task_surface import quick_origin
from cli.commands.documents import (
    entries_execute_run,
    entries_sources_run,
    entries_task_result_run,
    entries_unlink_run,
)
from tests.shared.file_catalog_fixtures import actor, admit, data  # noqa: F401

pytestmark = pytest.mark.tenancy


async def _seed_knowledge(tenant_id: int) -> dict[str, int]:
    md_body_v1 = "# Договор поставки\n\nПункт **1**: поставка в срок 10 дней."
    md_body_v2 = "# Договор поставки\n\nПункт **1**: поставка в срок 15 дней."
    html_body = "# Опасный черновик\n\n<script>alert(1)</script> текст"
    snip_body = "## Памятка по приёмке\n\nПроверить **акт** и подписи."
    local_body = "# Локальный регламент\n\nТолько для локальной обработки."

    async with async_session_maker() as session, session.begin():
        doc_cloud = KnowledgeDocument(
            tenant_id=tenant_id,
            title="Договор поставки №42",
            source_ref="dms:contract:42",
            citation_anchor="contract-42#sec-1",
            data_boundary="cloud",
            acl_scope="collection.source.view",
            counterparty="ООО Альфа",
        )
        doc_html = KnowledgeDocument(
            tenant_id=tenant_id,
            title="Черновик с HTML",
            source_ref="dms:html:99",
            citation_anchor="html-99#sec-1",
            data_boundary="cloud",
            acl_scope="collection.source.view",
        )
        doc_local = KnowledgeDocument(
            tenant_id=tenant_id,
            title="Локальный приказ",
            source_ref="dms:local:77",
            citation_anchor="local-77#sec-1",
            data_boundary="local_only",
            acl_scope="collection.source.view",
        )
        session.add_all([doc_cloud, doc_html, doc_local])
        await session.flush()

        rev_v1 = DocumentRevision(
            tenant_id=tenant_id,
            document_id=doc_cloud.id,
            version=1,
            content_hash=compute_content_hash(md_body_v1),
            body_text=md_body_v1,
            status="approved",
        )
        rev_v2 = DocumentRevision(
            tenant_id=tenant_id,
            document_id=doc_cloud.id,
            version=2,
            content_hash=compute_content_hash(md_body_v2),
            body_text=md_body_v2,
            status="draft",
        )
        rev_html = DocumentRevision(
            tenant_id=tenant_id,
            document_id=doc_html.id,
            version=1,
            content_hash=compute_content_hash(html_body),
            body_text=html_body,
            status="draft",
        )
        rev_local = DocumentRevision(
            tenant_id=tenant_id,
            document_id=doc_local.id,
            version=1,
            content_hash=compute_content_hash(local_body),
            body_text=local_body,
            status="draft",
        )
        snippet_cloud = KnowledgeSnippet(
            tenant_id=tenant_id,
            context_type="knowledge",
            title="Памятка по приёмке",
            source_ref="kb:acceptance:1",
            citation_anchor="kb-1#para-1",
            data_boundary="cloud",
            acl_scope="collection.source.view",
            revision_hash=compute_content_hash(snip_body),
            excerpt=snip_body,
        )
        snippet_local = KnowledgeSnippet(
            tenant_id=tenant_id,
            context_type="knowledge",
            title="Закрытая памятка",
            source_ref="kb:local:2",
            citation_anchor="kb-2#para-1",
            data_boundary="local_only",
            acl_scope="collection.source.view",
            revision_hash=compute_content_hash(local_body),
            excerpt=local_body,
        )
        session.add_all([rev_v1, rev_v2, rev_html, rev_local, snippet_cloud, snippet_local])
        await session.flush()
        return {
            "doc_cloud_id": doc_cloud.id,
            "rev_v1_id": rev_v1.id,
            "rev_v2_id": rev_v2.id,
            "doc_html_id": doc_html.id,
            "rev_html_id": rev_html.id,
            "doc_local_id": doc_local.id,
            "rev_local_id": rev_local.id,
            "snippet_cloud_id": snippet_cloud.id,
            "snippet_local_id": snippet_local.id,
        }


def _mgr_scope(fixture_data, user=0, tenant=0):
    return (
        tenant_scope(fixture_data.tenants[tenant].id),
        permission_scope(fixture_data.users[user], member_grants=workspace_grants("manager")),
    )


async def test_document_and_knowledge_entry_parity_revocation_and_unlink_preserves_sources(
    data, monkeypatch  # noqa: F811
) -> None:
    monkeypatch.setattr(settings, "FILE_CATALOG_UI_ENABLED", False)
    seeded = await _seed_knowledge(data.tenants[0].id)

    t_ctx, p_ctx = _mgr_scope(data, user=0, tenant=0)
    with t_ctx, p_ctx:
        # 1. Same baseline operation in page/agent mode AND canonical task mode (pinned revision).
        page_out = await run_entry_operation(
            {
                "operation": "convert_to_text",
                "boundary": "cloud",
                "inputs": [
                    {
                        "kind": "document_version",
                        "resource_id": seeded["doc_cloud_id"],
                        "revision_id": seeded["rev_v1_id"],
                        "format": "markdown",
                    }
                ],
                "create_task": False,
            }
        )
        task_out = await run_entry_operation(
            {
                "operation": "convert_to_text",
                "boundary": "cloud",
                "inputs": [
                    {
                        "kind": "document_version",
                        "resource_id": seeded["doc_cloud_id"],
                        "revision_id": seeded["rev_v1_id"],
                        "format": "markdown",
                    }
                ],
                "create_task": True,
                "task_title": "Проверить текст договора №42",
            }
        )
        assert page_out.status == task_out.status == "converted_draft"
        assert page_out.applied is False and task_out.applied is False
        assert page_out.derivative_text == task_out.derivative_text
        assert "поставка в срок 10 дней." in task_out.derivative_text
        assert "**1**" not in task_out.derivative_text
        assert page_out.citations[0].source_ref == "dms:contract:42"
        assert page_out.citations[0].citation_anchor == "contract-42#sec-1"
        assert page_out.citations[0].revision_id == seeded["rev_v1_id"]
        assert task_out.task is not None
        doc_task_id = task_out.task.task_id

        # 2. Merge across document_version + knowledge_snippet + compare two revisions.
        merged = await run_entry_operation(
            {
                "operation": "merge_drafts",
                "boundary": "cloud",
                "inputs": [
                    {
                        "kind": "document_version",
                        "resource_id": seeded["doc_cloud_id"],
                        "revision_id": seeded["rev_v1_id"],
                        "format": "markdown",
                    },
                    {
                        "kind": "knowledge_snippet",
                        "resource_id": seeded["snippet_cloud_id"],
                        "format": "markdown",
                    },
                ],
                "create_task": True,
            }
        )
        assert merged.status == "merged_draft"
        assert len(merged.citations) == 2
        assert merged.task is not None
        merged_task_id = merged.task.task_id

        compared = await run_entry_operation(
            {
                "operation": "compare_drafts",
                "boundary": "cloud",
                "inputs": [
                    {
                        "kind": "document_version",
                        "resource_id": seeded["doc_cloud_id"],
                        "revision_id": seeded["rev_v1_id"],
                        "format": "markdown",
                    },
                    {
                        "kind": "document_version",
                        "resource_id": seeded["doc_cloud_id"],
                        "revision_id": seeded["rev_v2_id"],
                        "format": "markdown",
                    },
                ],
                "create_task": False,
            }
        )
        assert compared.status == "compared_draft"
        assert len(compared.changes) >= 1

        # 3. HTML document and wrong-boundary (local_only requested in cloud) fail closed with zero new tasks.
        with pytest.raises(ValueError):
            await run_entry_operation(
                {
                    "operation": "convert_to_text",
                    "boundary": "cloud",
                    "inputs": [
                        {
                            "kind": "document_version",
                            "resource_id": seeded["doc_html_id"],
                            "revision_id": seeded["rev_html_id"],
                            "format": "markdown",
                        }
                    ],
                    "create_task": True,
                }
            )
        with pytest.raises(DocumentUnavailable):
            await run_entry_operation(
                {
                    "operation": "convert_to_text",
                    "boundary": "cloud",
                    "inputs": [
                        {
                            "kind": "document_version",
                            "resource_id": seeded["doc_local_id"],
                            "revision_id": seeded["rev_local_id"],
                            "format": "markdown",
                        }
                    ],
                    "create_task": True,
                }
            )

        # 4. Reading task result while authorized succeeds; revoking boundary suppresses derivative fail-closed.
        live_res = await read_entry_task_result(doc_task_id, boundary="cloud")
        assert live_res.linked is True
        assert live_res.unavailable_count == 0
        assert live_res.derivative_suppressed is False
        assert "поставка в срок 10 дней." in (live_res.derivative_text or "")

        async with async_session_maker() as session, session.begin():
            await session.execute(
                update(KnowledgeDocument)
                .where(KnowledgeDocument.id == seeded["doc_cloud_id"])
                .values(data_boundary="local_only")
            )
        revoked_res = await read_entry_task_result(doc_task_id, boundary="cloud")
        assert revoked_res.unavailable_count == 1
        assert revoked_res.derivative_suppressed is True
        assert revoked_res.derivative_text is None
        assert revoked_res.citations[0].status == "unavailable"
        assert "Договор" not in revoked_res.citations[0].title

        # Restore boundary and verify contextual agent tools + quick_origin(knowledge).
        async with async_session_maker() as session, session.begin():
            await session.execute(
                update(KnowledgeDocument)
                .where(KnowledgeDocument.id == seeded["doc_cloud_id"])
                .values(data_boundary="cloud")
            )
        agent_sources = await documents_entry_sources(boundary="cloud")
        assert any(d["resource_id"] == seeded["doc_cloud_id"] for d in agent_sources["documents"])
        assert any(s["resource_id"] == seeded["snippet_cloud_id"] for s in agent_sources["snippets"])
        agent_run = await documents_entry_run(
            operation="convert_to_text",
            inputs=[{"kind": "knowledge_snippet", "resource_id": seeded["snippet_cloud_id"], "format": "markdown"}],
            boundary="cloud",
            create_task=False,
        )
        assert agent_run["status"] == "converted_draft"
        agent_task = await documents_entry_task_result(task_id=doc_task_id, boundary="cloud")
        assert agent_task["unavailable_count"] == 0

        kn_origin = await quick_origin(origin="knowledge", origin_id=seeded["snippet_cloud_id"], boundary="cloud")
        assert kn_origin["kind"] == "knowledge"
        assert kn_origin["source_ref"] == "kb:acceptance:1"
        with pytest.raises(PlannerUnavailable):
            await quick_origin(origin="knowledge", origin_id=seeded["snippet_local_id"], boundary="cloud")

        # 4b. Business API endpoint parity on the same real PostgreSQL rows.
        api_sources = await get_entry_sources(boundary="cloud", q="")
        assert any(d["resource_id"] == seeded["doc_cloud_id"] for d in api_sources.documents)
        api_run = await execute_entry_operation(
            EntryRunRequest.model_validate(
                {
                    "operation": "convert_to_text",
                    "boundary": "cloud",
                    "inputs": [
                        {
                            "kind": "document_version",
                            "resource_id": seeded["doc_cloud_id"],
                            "revision_id": seeded["rev_v1_id"],
                            "format": "markdown",
                        }
                    ],
                    "create_task": True,
                }
            )
        )
        assert api_run.task is not None
        api_task = await get_entry_task_result(task_id=api_run.task.task_id, boundary="cloud")
        assert api_task.unavailable_count == 0
        api_unlink = await delete_entry_task_link(task_id=api_run.task.task_id)
        assert api_unlink.underlying_resources_preserved is True

        # 5. Unlinking a task detaches bindings and preserves underlying KnowledgeDocument, Revision, Snippet.
        unlinked = await unlink_entry_task(merged_task_id)
        assert unlinked.linked is False
        assert unlinked.unlinked_count == 2
        assert unlinked.underlying_resources_preserved is True
        after_unlink = await read_entry_task_result(merged_task_id, boundary="cloud")
        assert after_unlink.linked is False
        assert after_unlink.citations == []

    # 6. Cross-tenant isolation: Tenant B cannot read Tenant A's document, snippet, or task.
    t_foreign, p_foreign = _mgr_scope(data, user=1, tenant=1)
    with t_foreign, p_foreign:
        with pytest.raises(DocumentUnavailable):
            await run_entry_operation(
                {
                    "operation": "convert_to_text",
                    "boundary": "cloud",
                    "inputs": [{"kind": "document_version", "resource_id": seeded["doc_cloud_id"]}],
                }
            )
        with pytest.raises(DocumentUnavailable):
            await read_entry_task_result(doc_task_id, boundary="cloud")
        with pytest.raises(DocumentUnavailable):
            await unlink_entry_task(doc_task_id)

    # 7. CLI parity (_run_as under workspace slug + actor id).
    cli_sources = await entries_sources_run(data.tenants[0].slug, str(data.users[0].id), boundary="cloud")
    assert any(d["resource_id"] == seeded["doc_cloud_id"] for d in cli_sources.documents)
    cli_run = await entries_execute_run(
        data.tenants[0].slug,
        str(data.users[0].id),
        operation="convert_to_text",
        inputs=[{"kind": "knowledge_snippet", "resource_id": seeded["snippet_cloud_id"], "format": "markdown"}],
        boundary="cloud",
        create_task=True,
    )
    assert cli_run.task is not None
    cli_res = await entries_task_result_run(cli_run.task.task_id, data.tenants[0].slug, str(data.users[0].id))
    assert cli_res.unavailable_count == 0
    cli_unlink = await entries_unlink_run(cli_run.task.task_id, data.tenants[0].slug, str(data.users[0].id))
    assert cli_unlink.underlying_resources_preserved is True

    # Verify underlying DB rows are 100% intact after unlinking.
    async with async_session_maker() as session:
        assert await session.get(KnowledgeDocument, seeded["doc_cloud_id"]) is not None
        assert await session.get(DocumentRevision, seeded["rev_v1_id"]) is not None
        assert await session.get(KnowledgeSnippet, seeded["snippet_cloud_id"]) is not None
        task_row = await session.get(Task, merged_task_id)
        assert task_row is not None


async def test_web_default_off_nav_suppression_and_file_metadata_handoff_preserve_file(
    data, monkeypatch  # noqa: F811
) -> None:
    seeded = await _seed_knowledge(data.tenants[0].id)
    with actor(data) as args:
        await admit(args, "spec.pdf", "old.pdf")

    async with async_session_maker() as session, session.begin():
        present_file = await session.scalar(
            select(FileCatalogObject).where(
                FileCatalogObject.connection_id == data.connections[0],
                FileCatalogObject.name == "spec.pdf",
            )
        )
        missing_file = await session.scalar(
            select(FileCatalogObject).where(
                FileCatalogObject.connection_id == data.connections[0],
                FileCatalogObject.name == "old.pdf",
            )
        )
        assert present_file is not None and missing_file is not None
        missing_file.lifecycle_state = "missing"
        missing_file.missing_since = datetime.now(timezone.utc)
        user_secret = secrets.token_hex(12)
        await session.execute(
            update(User)
            .where(User.id.in_([u.id for u in data.users]))
            .values(hashed_password=get_password_hash(user_secret))
        )

    app = create_application()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://testserver", follow_redirects=False) as client:
        page = await client.get("/login")
        csrf = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
        login_resp = await client.post(
            "/login",
            data={"username": data.users[0].username, "password": user_secret, "_csrf": csrf},
        )
        assert login_resp.status_code in (302, 303)

        # Default-off: Files nav link suppressed from desktop sidebar, /knowledge/files stays 404,
        # and /documents + /knowledge display honest source-type availability.
        monkeypatch.setattr(settings, "FILE_CATALOG_UI_ENABLED", False)
        assert (await client.get("/knowledge/files")).status_code == 404
        for path in ("/documents", "/knowledge"):
            resp = await client.get(path)
            assert resp.status_code == 200
            dom = BeautifulSoup(resp.text, "html.parser")
            desktop_nav = dom.select_one("nav#nav-desktop")
            assert desktop_nav is not None
            assert not desktop_nav.select('a[href="/web/knowledge/files"], a[href="/knowledge/files"]')
            sources_box = dom.select_one("[data-p22-t92-sources]")
            assert sources_box is not None
            assert sources_box.select_one('[data-source-type="file_catalog"][data-source-status="disabled"]')
            assert sources_box.select_one('[data-source-type="private_file_results"][data-source-status="unavailable"]')
            assert sources_box.select_one('[data-source-type="local_file_connector"][data-source-status="unavailable"]')

        # POST /documents/entry-run creates a canonical task with cited derivative and link.
        docs_page = await client.get("/documents")
        csrf_docs = re.search(r'name="_csrf" value="([^"]+)"', docs_page.text).group(1)
        no_csrf = await client.post(
            "/documents/entry-run",
            data={
                "boundary": "cloud",
                "operation": "convert_to_text",
                "document_ref": f"{seeded['doc_cloud_id']}:{seeded['rev_v1_id']}",
            },
        )
        assert no_csrf.status_code == 403
        run_resp = await client.post(
            "/documents/entry-run",
            data={
                "_csrf": csrf_docs,
                "boundary": "cloud",
                "operation": "convert_to_text",
                "source_format": "markdown",
                "document_ref": f"{seeded['doc_cloud_id']}:{seeded['rev_v1_id']}",
                "create_task": "1",
                "task_title": "Веб-задача по договору",
            },
        )
        assert run_resp.status_code == 200
        run_dom = BeautifulSoup(run_resp.text, "html.parser")
        assert run_dom.select_one("[data-p22-t92-entry-result]") is not None
        assert run_dom.select_one("[data-p22-t92-task-link] a") is not None
        assert "dms:contract:42" in run_resp.text

        # POST /knowledge/entry-run creates a canonical task from knowledge snippet.
        kn_page = await client.get("/knowledge")
        csrf_kn = re.search(r'name="_csrf" value="([^"]+)"', kn_page.text).group(1)
        kn_resp = await client.post(
            "/knowledge/entry-run",
            data={
                "_csrf": csrf_kn,
                "boundary": "cloud",
                "operation": "convert_to_text",
                "source_format": "markdown",
                "snippet_id": str(seeded["snippet_cloud_id"]),
                "create_task": "1",
            },
        )
        assert kn_resp.status_code == 200
        assert "kb:acceptance:1" in kn_resp.text

        # When FILE_CATALOG_UI_ENABLED=True: sidebar offers Files, present file creates metadata-only task,
        # missing file fails closed (404), and unlinking preserves the FileCatalogObject row.
        monkeypatch.setattr(settings, "FILE_CATALOG_UI_ENABLED", True)
        docs_on = await client.get("/documents")
        dom_on = BeautifulSoup(docs_on.text, "html.parser")
        assert dom_on.select_one(
            'nav#nav-desktop a[href="/web/knowledge/files"], nav#nav-desktop a[href="/knowledge/files"]'
        )

        detail_present = await client.get(
            f"/knowledge/files/{present_file.id}", params={"connection_id": data.connections[0]}
        )
        assert detail_present.status_code == 200
        assert detail_present.headers["cache-control"] == "no-store"
        assert detail_present.headers["referrer-policy"] == "no-referrer"
        detail_dom = BeautifulSoup(detail_present.text, "html.parser")
        assert detail_dom.select_one("[data-file-catalog-detail]") is not None
        assert not detail_dom.select("#page-content img")
        assert "не резервные копии" in detail_dom.get_text()
        assert "Открытие оригинала пока недоступно" in detail_dom.get_text()
        assert not detail_dom.select(
            '#page-content a[href^="http"], #page-content a[href^="file:"], #page-content a[href^="javascript:"]'
        )
        csrf_file = re.search(r'name="_csrf" value="([^"]+)"', detail_present.text).group(1)
        file_task_resp = await client.post(
            f"/knowledge/files/{present_file.id}/task-entry",
            params={"connection_id": data.connections[0]},
            data={"_csrf": csrf_file, "task_title": "Проверить метаданные spec.pdf"},
        )
        assert file_task_resp.status_code == 200
        task_match = re.search(r'href="/(?:web/)?tasks/([0-9]+)"', file_task_resp.text)
        assert task_match is not None
        file_task_id = int(task_match.group(1))

        missing_resp = await client.post(
            f"/knowledge/files/{missing_file.id}/task-entry",
            params={"connection_id": data.connections[0]},
            data={"_csrf": csrf_file, "task_title": "Не должно сработать"},
        )
        assert missing_resp.status_code == 404

    t_ctx, p_ctx = _mgr_scope(data, user=0, tenant=0)
    with t_ctx, p_ctx:
        # quick_origin(file) respects present vs missing & flag off.
        f_origin = await quick_origin(
            origin="file", origin_id=present_file.id, connection_id=data.connections[0], boundary="cloud"
        )
        assert f_origin["kind"] == "file"
        with pytest.raises(PlannerUnavailable):
            await quick_origin(
                origin="file", origin_id=missing_file.id, connection_id=data.connections[0], boundary="cloud"
            )
        sources_on = await list_entry_sources(boundary="cloud")
        assert any(f["resource_id"] == present_file.id for f in sources_on.files)
        assert all(f["resource_id"] != missing_file.id for f in sources_on.files)

        # Unlinking preserves FileCatalogObject in PostgreSQL.
        unlink_file = await unlink_entry_task(file_task_id)
        assert unlink_file.unlinked_count == 1
        assert unlink_file.underlying_resources_preserved is True

    async with async_session_maker() as session:
        preserved = await session.get(FileCatalogObject, present_file.id)
        assert preserved is not None
        assert preserved.name == "spec.pdf"
