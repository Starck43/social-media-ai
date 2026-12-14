"""PostgreSQL DB integration checks for P22-T94 Cases authorized handoff slice.

Runs against a disposable, isolated PostgreSQL test schema (`test_schema`).
Tests real tenant isolation, ACL visibility, `quick_origin(origin='case')`, canonical `Task` creation,
`TaskRun` result linkage, linked `KnowledgeDocument`, and fail-closed denial.
"""

from __future__ import annotations

import base64
import os
import secrets
from datetime import datetime, timezone

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import KnowledgeDocument, KnowledgeSnippet, Role, Tenant, TenantUser, User, WorkspaceRole
from app.models.planner import TaskPlanRevision, TaskRun
from app.services.cases.handoff import linked_outputs_for_cases, resolve_case_origin
from app.services.planner.tasks import PlannerUnavailable
from app.services.workspace import task_hub
from app.services.workspace.task_surface import quick_origin
from app.types import PlatformRoleType

pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]


@pytest.fixture(autouse=True)
def _pii_keys(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PII_INDEX_KEY", base64.urlsafe_b64encode(os.urandom(32)).decode())


class _PermsView:
    def __init__(self, allowed: set[tuple[str, str]]) -> None:
        self._allowed = allowed

    def can(self, resource: str, action: str) -> bool:
        val = getattr(action, "db_value", str(action))
        return (resource, val) in self._allowed


async def _seed_workspace(session, *, prefix: str):
    slug = f"{prefix}-{secrets.token_hex(4)}"
    tenant = Tenant(name=f"Workspace {slug}", slug=slug, is_active=True)
    session.add(tenant)
    await session.flush()

    user_role = await session.scalar(select(Role).where(Role.codename == PlatformRoleType.USER.value))
    owner_role = await session.scalar(select(WorkspaceRole).where(WorkspaceRole.codename == "owner"))
    viewer_role = await session.scalar(select(WorkspaceRole).where(WorkspaceRole.codename == "viewer"))
    assert user_role is not None
    assert owner_role is not None and viewer_role is not None

    owner = User(
        username=f"own_{secrets.token_hex(4)}",
        email=f"own_{secrets.token_hex(4)}@example.test",
        hashed_password="x",
        is_active=True,
        role_id=user_role.id,
    )
    session.add(owner)
    await session.flush()

    membership = TenantUser(
        tenant_id=tenant.id,
        channel="web",
        external_user_id=str(owner.id),
        user_id=owner.id,
        role_id=owner_role.id,
        is_active=True,
    )
    session.add(membership)
    await session.flush()
    return tenant, owner


async def test_cases_evidence_to_canonical_task_and_result_link_db():
    async with async_session_maker() as session, session.begin():
        tenant_a, owner_a = await _seed_workspace(session, prefix="p22t94a")
        tenant_b, owner_b = await _seed_workspace(session, prefix="p22t94b")

        case_snippet = KnowledgeSnippet(
            tenant_id=tenant_a.id,
            context_type="case",
            title="КП Поставщик Альфа",
            source_ref="mail:alpha-001",
            citation_anchor="sheet:1#A1",
            data_boundary="cloud",
            acl_scope="public",
            revision_hash="sha256:alpha001",
            excerpt="Цена 95 000 руб. с НДС",
            extraction_limit_note="",
        )
        other_snippet = KnowledgeSnippet(
            tenant_id=tenant_a.id,
            context_type="knowledge",
            title="База знаний не закупка",
            source_ref="kb:1",
            citation_anchor="doc#1",
            data_boundary="cloud",
            acl_scope="public",
            revision_hash="sha256:kb001",
            excerpt="Справочная запись",
            extraction_limit_note="",
        )
        session.add_all([case_snippet, other_snippet])
        await session.flush()

        linked_doc = KnowledgeDocument(
            tenant_id=tenant_a.id,
            title="Договор с Альфа",
            document_type="contract",
            source_ref="doc:alpha",
            citation_anchor="sec:1",
            data_boundary="cloud",
            acl_scope="public",
            counterparty="ООО Альфа",
            case_evidence_id=case_snippet.id,
            owner_user_id=owner_a.id,
        )
        session.add(linked_doc)
        await session.flush()

        with tenant_scope(tenant_a.id), permission_scope(owner_a, is_owner=True):
            origin = await quick_origin(origin="case", origin_id=case_snippet.id, boundary="cloud", session=session)
            assert origin["kind"] == "case"
            assert origin["id"] == case_snippet.id
            assert origin["href"] == f"/web/cases?boundary=cloud#case-{case_snippet.id}"

            # Wrong context_type fails closed
            with pytest.raises(PlannerUnavailable):
                await resolve_case_origin(other_snippet.id, boundary="cloud", session=session)

            # Create canonical task linked to case
            created = await task_hub.create_task(
                title="Проверить КП Альфа",
                description="Сверить сроки поставки",
                origin="case",
                origin_id=case_snippet.id,
                boundary="cloud",
                session=session,
            )
            assert f"/web/cases?boundary=cloud#case-{case_snippet.id}" in created.description

            now = datetime.now(timezone.utc)
            session.add(
                TaskPlanRevision(
                    tenant_id=tenant_a.id,
                    task_id=created.id,
                    revision=1,
                    definition_encrypted="fixture",
                )
            )
            await session.flush()

            run = TaskRun(
                tenant_id=tenant_a.id,
                task_id=created.id,
                revision=1,
                manual_actor_id=owner_a.id,
                principal_id=owner_a.id,
                request_key=f"p22t94-{secrets.token_hex(6)}",
                fingerprint="p22t94-fixture",
                effective_at=now,
                admitted_inputs_encrypted="fixture",
                status="done",
            )
            session.add(run)
            await session.flush()

            perms_full = _PermsView({("plannertask", "view"), ("source", "view")})
            outputs = await linked_outputs_for_cases(
                [case_snippet.id],
                boundary="cloud",
                perms=perms_full,
                session=session,
            )
            assert outputs["tasks_access_state"] == "available"
            linked_tasks = outputs["tasks_by_case"][case_snippet.id]
            assert len(linked_tasks) == 1
            assert linked_tasks[0]["id"] == created.id
            assert linked_tasks[0]["task_url"] == f"/web/tasks/{created.id}"
            assert linked_tasks[0]["results_url"] == f"/web/tasks/{created.id}/results"
            linked_docs = outputs["documents_by_case"][case_snippet.id]
            assert len(linked_docs) == 1
            assert linked_docs[0]["id"] == linked_doc.id

            # Viewer without plannertask.view gets fail-closed denied state
            denied_outputs = await linked_outputs_for_cases(
                [case_snippet.id],
                boundary="cloud",
                perms=_PermsView({("source", "view")}),
                session=session,
            )
            assert denied_outputs["tasks_access_state"] == "denied"
            assert denied_outputs["tasks_by_case"][case_snippet.id] == []

        # Fail-closed denial when caller lacks botaction.view in same tenant
        with tenant_scope(tenant_a.id), permission_scope(owner_a, member_grants=frozenset({("source", "view")})):
            with pytest.raises(PermissionError, match="case_origin_denied"):
                await resolve_case_origin(case_snippet.id, boundary="cloud", session=session)

        # Cross-tenant isolation: tenant B cannot resolve tenant A's case
        with tenant_scope(tenant_b.id), permission_scope(owner_b, is_owner=True):
            with pytest.raises(PlannerUnavailable):
                await resolve_case_origin(case_snippet.id, boundary="cloud", session=session)

        await session.rollback()
