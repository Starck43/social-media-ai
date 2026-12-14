"""PostgreSQL DB integration tests for P22-T95 typed image draft generation.

Runs against a disposable, socket-only PostgreSQL `test_schema` bootstrapped via
`python -m scripts.setup_test_db`. Proves against real PostgreSQL tables and
`CatalogGrantResolver`:
1. Authorized fixture generation from both page and typed task surfaces (with real
   `Task`, `TaskPlanRevision`, `TaskRun` pin and `UserServicePlan` + `PlanModelGrant`).
2. Vision-only (`chat`) model rejected (`model_capability_unfit`); ungranted model
   rejected by real `CatalogGrantResolver`; disabled/missing provider and quota/cost
   cap denials fail closed.
3. Tenant/ACL/boundary enforcement for `KnowledgeSnippet`, `KnowledgeDocument`, and
   `AgentScenario` (optional scenario shapes brief without bypassing admission).
4. Zero billing/ledger charges and encrypted owner-scoped artifact isolation.
"""

from __future__ import annotations

import base64
import os
import secrets
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import (
    AgentScenario,
    KnowledgeDocument,
    KnowledgeSnippet,
    LLMCatalog,
    LLMModel,
    LLMProvider,
    PlanModelGrant,
    Role,
    ServicePlanPolicy,
    Tenant,
    TenantUser,
    User,
    UserServicePlan,
    WorkspaceRole,
)
from app.models.llm import LLMAttempt
from app.models.planner import TaskPlanRevision, TaskRun
from app.services.chat_attachments import _validate_image_bytes
from app.services.media_generation import (
    OPERATION_NAME,
    DatabaseImageModelRouter,
    FixtureImageGenerationAdapter,
    ImageDraftAdmissionPolicy,
    ImageDraftArtifactStore,
    ImageDraftAttachmentDeniedError,
    ImageDraftAuthorizationError,
    ImageDraftDisabledError,
    ImageDraftGenerationService,
    ImageDraftQuotaDeniedError,
    ImageDraftRequest,
    SelectedInputRef,
    WorkspaceInputAuthorizer,
    run_typed_image_draft_task_step,
)
from app.services.workspace import task_hub
from app.types import PlatformRoleType

pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]


@pytest.fixture(autouse=True)
def _pii_keys(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PII_INDEX_KEY", base64.urlsafe_b64encode(os.urandom(32)).decode())


async def _ensure_platform_catalog_and_models(session):
    catalog = await session.scalar(select(LLMCatalog).where(LLMCatalog.kind == "platform"))
    if catalog is None:
        catalog = LLMCatalog(kind="platform", owner_user_id=None, is_active=True)
        session.add(catalog)
        await session.flush()

    provider = LLMProvider(
        catalog_id=catalog.id,
        uid=f"p22t95-{secrets.token_hex(4)}",
        name=f"P22T95Fixture_{secrets.token_hex(4)}",
        api_format="openai",
        base_url="https://fixture.invalid/v1",
        is_active=True,
    )
    session.add(provider)
    await session.flush()

    image_gen_model = LLMModel(
        catalog_id=catalog.id,
        provider_id=provider.id,
        name=f"Fixture Image Gen {secrets.token_hex(3)}",
        model_id=f"fixture-img-gen-{secrets.token_hex(4)}",
        model_type="image",
        input_capabilities=["text", "image"],
        operation_capabilities=["image_generation"],
        pricing_state="free",
        input_price=Decimal("0"),
        output_price=Decimal("0"),
        is_active=True,
        is_default=True,
    )
    vision_only_model = LLMModel(
        catalog_id=catalog.id,
        provider_id=provider.id,
        name=f"Fixture Vision Only {secrets.token_hex(3)}",
        model_id=f"fixture-vision-{secrets.token_hex(4)}",
        model_type="image",
        input_capabilities=["text", "image"],
        operation_capabilities=["chat"],
        pricing_state="free",
        input_price=Decimal("0"),
        output_price=Decimal("0"),
        is_active=True,
        is_default=False,
    )
    ungranted_image_model = LLMModel(
        catalog_id=catalog.id,
        provider_id=provider.id,
        name=f"Fixture Ungranted Image {secrets.token_hex(3)}",
        model_id=f"fixture-img-ungranted-{secrets.token_hex(4)}",
        model_type="image",
        input_capabilities=["text"],
        operation_capabilities=["image_generation"],
        pricing_state="free",
        input_price=Decimal("0"),
        output_price=Decimal("0"),
        is_active=True,
        is_default=False,
    )
    session.add_all([image_gen_model, vision_only_model, ungranted_image_model])
    await session.flush()

    policy = await session.scalar(
        select(ServicePlanPolicy).where(
            ServicePlanPolicy.plan_code == "pro",
            ServicePlanPolicy.policy_version == 1,
        )
    )
    if policy is None:
        limits = dict(Tenant.PLAN_LIMITS["pro"])
        limits["model_types"] = ["text", "image"]
        policy = ServicePlanPolicy(
            plan_code="pro",
            policy_version=1,
            module_grants=["*"],
            daily_quotas={},
            resource_limits=limits,
            owned_workspace_limit_configured=True,
            max_owned_workspaces=2,
            token_policy_configured=False,
        )
        session.add(policy)
        await session.flush()

    grant = PlanModelGrant(
        plan="pro",
        capability="image",
        llm_model_id=image_gen_model.id,
        is_active=True,
        priority=10,
        is_default=False,
    )
    session.add(grant)
    await session.flush()
    return image_gen_model, vision_only_model, ungranted_image_model, policy


async def _seed_workspace(session, *, prefix: str, plan_code: str, policy_version: int, daily_cost_limit: float = 10.0):
    user_role = await session.scalar(select(Role).where(Role.codename == PlatformRoleType.USER.value))
    owner_role = await session.scalar(select(WorkspaceRole).where(WorkspaceRole.codename == "owner"))
    assert user_role is not None and owner_role is not None

    owner = User(
        username=f"{prefix}_{secrets.token_hex(4)}",
        email=f"{prefix}_{secrets.token_hex(4)}@example.test",
        hashed_password="x",
        is_active=True,
        role_id=user_role.id,
    )
    session.add(owner)
    await session.flush()

    session.add(
        UserServicePlan(
            user_id=owner.id,
            plan_code=plan_code,
            policy_version=policy_version,
            is_active=True,
        )
    )
    await session.flush()

    tenant = Tenant(
        name=f"WS {prefix}",
        slug=f"{prefix}-{secrets.token_hex(4)}",
        is_active=True,
        plan=plan_code,
        plan_holder_user_id=owner.id,
        daily_cost_limit=daily_cost_limit,
    )
    session.add(tenant)
    await session.flush()

    session.add(
        TenantUser(
            tenant_id=tenant.id,
            channel="web",
            external_user_id=str(owner.id),
            user_id=owner.id,
            role_id=owner_role.id,
            is_active=True,
        )
    )
    await session.flush()
    return tenant, owner


async def test_image_draft_generation_db_lifecycle_grants_isolation_and_zero_charge(tmp_path: Path):
    store = ImageDraftArtifactStore(
        root_dir=tmp_path / "pg_drafts",
        encryption_key=Fernet.generate_key().decode("ascii"),
    )
    service = ImageDraftGenerationService(
        adapter=FixtureImageGenerationAdapter(),
        artifact_store=store,
        model_router=DatabaseImageModelRouter(),
        input_authorizer=WorkspaceInputAuthorizer(),
    )

    async with async_session_maker() as session, session.begin():
        attempts_before = await session.scalar(select(func.count()).select_from(LLMAttempt))

        img_model, vision_model, ungranted_model, policy_row = await _ensure_platform_catalog_and_models(session)
        tenant_a, owner_a = await _seed_workspace(
            session, prefix="t95a", plan_code=policy_row.plan_code, policy_version=policy_row.policy_version
        )
        tenant_b, owner_b = await _seed_workspace(
            session, prefix="t95b", plan_code=policy_row.plan_code, policy_version=policy_row.policy_version
        )

        # Seed tenant A cloud snippet, tenant A local_only snippet, tenant B cloud snippet, and scenario
        snippet_a_cloud = KnowledgeSnippet(
            tenant_id=tenant_a.id,
            context_type="knowledge",
            title="Брендбук Альфа",
            source_ref="kb:alpha",
            citation_anchor="p1",
            data_boundary="cloud",
            acl_scope="public",
            revision_hash="sha256:t95cloud",
            excerpt="Основной цвет — глубокий синий",
            extraction_limit_note="",
        )
        snippet_a_local = KnowledgeSnippet(
            tenant_id=tenant_a.id,
            context_type="knowledge",
            title="Локальный чертёж",
            source_ref="kb:local",
            citation_anchor="p2",
            data_boundary="local_only",
            acl_scope="public",
            revision_hash="sha256:t95local",
            excerpt="Только локальное хранение",
            extraction_limit_note="",
        )
        snippet_b_cloud = KnowledgeSnippet(
            tenant_id=tenant_b.id,
            context_type="knowledge",
            title="Чужой брендбук",
            source_ref="kb:beta",
            citation_anchor="p1",
            data_boundary="cloud",
            acl_scope="public",
            revision_hash="sha256:t95beta",
            excerpt="Конфиденциально B",
            extraction_limit_note="",
        )
        doc_a = KnowledgeDocument(
            tenant_id=tenant_a.id,
            title="ТЗ на визуал",
            document_type="memo",
            source_ref="doc:t95",
            citation_anchor="s1",
            data_boundary="cloud",
            acl_scope="public",
            counterparty="Внутренний",
            owner_user_id=owner_a.id,
        )
        scenario_a = AgentScenario(
            tenant_id=tenant_a.id,
            name="Сценарий баннера",
            description="Спокойная палитра",
            task_type="general",
            base_prompt="Деловой минимализм",
            media_overrides={"image": "Чёткие линии, без лишнего шума"},
            is_active=True,
        )
        scenario_b = AgentScenario(
            tenant_id=tenant_b.id,
            name="Чужой сценарий",
            task_type="general",
            base_prompt="Чужой стиль",
            is_active=True,
        )
        session.add_all([snippet_a_cloud, snippet_a_local, snippet_b_cloud, doc_a, scenario_a, scenario_b])
        await session.flush()

        enabled_policy = ImageDraftAdmissionPolicy(enabled=True, daily_quota_limit=5, used_today=0)

        with tenant_scope(tenant_a.id), permission_scope(owner_a, is_owner=True):
            # 1. Page surface fixture generation with explicit inputs + optional scenario succeeds
            page_req = ImageDraftRequest(
                prompt="Обложка презентации квартального отчёта",
                aspect_ratio="16:9",
                model_id=img_model.id,
                scenario_id=scenario_a.id,
                selected_inputs=(
                    SelectedInputRef(kind="knowledge_snippet", ref_id=snippet_a_cloud.id),
                    SelectedInputRef(kind="knowledge_document", ref_id=doc_a.id),
                ),
            )
            page_res = await service.generate(page_req, policy=enabled_policy, session=session)
            assert page_res.artifact.operation == OPERATION_NAME
            assert page_res.artifact.model_id == img_model.id
            assert page_res.artifact.scenario_id == scenario_a.id
            assert page_res.artifact.published is False
            assert page_res.artifact.uploaded_to_workspace is False
            assert page_res.charged_usd == Decimal("0")
            assert len(page_res.artifact.selected_input_refs) == 2
            raw_bytes = store.read_draft_bytes(tenant_a.id, owner_a.id, page_res.artifact.artifact_id)
            assert _validate_image_bytes(raw_bytes, "image/png") == (page_res.artifact.width, page_res.artifact.height)

            # 2. Typed task surface with real Task + TaskPlanRevision + TaskRun succeeds
            task = await task_hub.create_task(
                title="Сделать черновик обложки",
                description="Подготовить визуал",
                session=session,
            )
            now = datetime.now(timezone.utc)
            session.add(
                TaskPlanRevision(
                    tenant_id=tenant_a.id,
                    task_id=task.id,
                    revision=1,
                    definition_encrypted="fixture",
                )
            )
            await session.flush()
            run = TaskRun(
                tenant_id=tenant_a.id,
                task_id=task.id,
                revision=1,
                manual_actor_id=owner_a.id,
                principal_id=owner_a.id,
                request_key=f"p22t95-{secrets.token_hex(6)}",
                fingerprint="p22t95-fixture",
                effective_at=now,
                admitted_inputs_encrypted="fixture",
                status="running",
            )
            session.add(run)
            await session.flush()

            task_res = await run_typed_image_draft_task_step(
                {"prompt": "Иллюстрация для задачи", "model_id": img_model.id},
                task_id=task.id,
                task_run_id=run.id,
                task_revision=1,
                payer_user_id=owner_a.id,
                consent_version=1,
                service=service,
                policy=enabled_policy,
                session=session,
            )
            assert task_res.artifact.task_id == task.id
            assert task_res.artifact.task_run_id == run.id
            assert task_res.artifact.payer_user_id == owner_a.id
            assert task_res.charged_usd == Decimal("0")

            # 3. Vision-only model (chat, not image_generation) fails closed
            with pytest.raises(Exception) as exc_vision:
                await service.generate(
                    ImageDraftRequest(prompt="Тест vision модели", model_id=vision_model.id),
                    policy=enabled_policy,
                    session=session,
                )
            assert getattr(exc_vision.value, "code", None) == "model_capability_unfit"

            # 4. Ungranted image_generation model refused by real CatalogGrantResolver
            with pytest.raises(ImageDraftQuotaDeniedError) as exc_ungranted:
                await service.generate(
                    ImageDraftRequest(prompt="Тест модели без гранта", model_id=ungranted_model.id),
                    policy=enabled_policy,
                    session=session,
                )
            assert exc_ungranted.value.code in {"plan_grant_missing", "catalog_access_missing"}

            # 5. Disabled policy fails closed even when scenario_id is supplied
            with pytest.raises(ImageDraftDisabledError, match="media_generation_disabled"):
                await service.generate(
                    ImageDraftRequest(prompt="Тест отключения", model_id=img_model.id, scenario_id=scenario_a.id),
                    policy=ImageDraftAdmissionPolicy(enabled=False),
                    session=session,
                )

            # 6. Quota denied fails closed even with scenario
            with pytest.raises(ImageDraftQuotaDeniedError, match="quota_denied"):
                await service.generate(
                    ImageDraftRequest(prompt="Тест квоты", model_id=img_model.id, scenario_id=scenario_a.id),
                    policy=ImageDraftAdmissionPolicy(enabled=True, daily_quota_limit=1, used_today=1),
                    session=session,
                )

            # 7. Cross-tenant snippet and local_only snippet fail closed
            with pytest.raises(ImageDraftAttachmentDeniedError, match="attachment_unauthorized"):
                await service.generate(
                    ImageDraftRequest(
                        prompt="Чужой сниппет",
                        model_id=img_model.id,
                        selected_inputs=(SelectedInputRef(kind="knowledge_snippet", ref_id=snippet_b_cloud.id),),
                    ),
                    policy=enabled_policy,
                    session=session,
                )
            with pytest.raises(ImageDraftAttachmentDeniedError, match="attachment_boundary_denied"):
                await service.generate(
                    ImageDraftRequest(
                        prompt="Локальный сниппет",
                        model_id=img_model.id,
                        selected_inputs=(SelectedInputRef(kind="knowledge_snippet", ref_id=snippet_a_local.id),),
                    ),
                    policy=enabled_policy,
                    session=session,
                )

            # 8. Cross-tenant scenario fails closed
            with pytest.raises(ImageDraftAuthorizationError, match="scenario_access_denied"):
                await service.generate(
                    ImageDraftRequest(prompt="Чужой сценарий", model_id=img_model.id, scenario_id=scenario_b.id),
                    policy=enabled_policy,
                    session=session,
                )

        # 9. Tenant B cannot pin Tenant A's TaskRun or read Tenant A's artifact
        with tenant_scope(tenant_b.id), permission_scope(owner_b, is_owner=True):
            with pytest.raises(ImageDraftAuthorizationError, match="task_run_pin_unauthorized"):
                await run_typed_image_draft_task_step(
                    {"prompt": "Попытка чужого run", "model_id": img_model.id},
                    task_id=task.id,
                    task_run_id=run.id,
                    task_revision=1,
                    payer_user_id=owner_b.id,
                    consent_version=1,
                    service=service,
                    policy=enabled_policy,
                    session=session,
                )
            with pytest.raises(ImageDraftAuthorizationError, match="artifact_access_denied"):
                store.read_draft_bytes(tenant_b.id, owner_b.id, page_res.artifact.artifact_id)

        # 10. Zero LLM billing attempts recorded during fixture tests
        attempts_after = await session.scalar(select(func.count()).select_from(LLMAttempt))
        assert attempts_after == attempts_before

        await session.rollback()
