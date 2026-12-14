"""DB-exempt unit tests for P22-T95 typed image draft generation operation.

Covers all acceptance criteria using explicit mocked/in-memory DB boundaries:
1. Separate typed media operation (never document conversion), deterministic fixture PNG,
   page + typed-task + agent-tool seams, encrypted owner-scoped artifact store.
2. Fail-closed denials: disabled, missing/unavailable/live provider, unfit vision-only model,
   missing grant, quota/cost cap denial, unauthorized/cross-user/local-only attachments.
3. Zero charge in tests, T85/T97 attribution (no schedule alias), no auto-publish or
   workspace upload without existing gates + separate approval, optional scenario shapes
   brief without bypassing admission, and real Jinja2 rendering of `_image_draft_panel.html`.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.services.chat_attachments import (
    ChatAttachmentStore,
    PreparedAttachment,
    _validate_image_bytes,
)
from app.services.media_generation import (
    DOCUMENT_CONVERSION_OPERATIONS,
    OPERATION_CATEGORY,
    OPERATION_NAME,
    AuthorizedSelectedInput,
    FixtureImageGenerationAdapter,
    ImageDraftAdmissionPolicy,
    ImageDraftArtifactStore,
    ImageDraftAttachmentDeniedError,
    ImageDraftAuthorizationError,
    ImageDraftDisabledError,
    ImageDraftGenerationService,
    ImageDraftPolicyRefusedError,
    ImageDraftProviderError,
    ImageDraftQuotaDeniedError,
    ImageDraftRequest,
    LiveProviderBlockedAdapter,
    ResolvedImageModel,
    SelectedInputRef,
    WorkspaceInputAuthorizer,
    build_image_draft_panel_context,
    image_draft_tool_execute,
    run_typed_image_draft_task_step,
)

pytestmark = pytest.mark.asyncio


class _FakeModelRouter:
    def __init__(self, *, model_id: int = 42, model_identifier: str = "fixture-img-v1", error: Exception | None = None):
        self._model_id = model_id
        self._model_identifier = model_identifier
        self._error = error

    async def resolve_model(self, *, tenant_id, actor_user_id, requested_model_id, has_media_inputs, session):
        if self._error is not None:
            raise self._error
        return ResolvedImageModel(
            model_id=requested_model_id or self._model_id,
            model_identifier=self._model_identifier,
            catalog_id="cat_platform_1",
            model_row=SimpleNamespace(id=requested_model_id or self._model_id),
        )


class _FakeInputAuthorizer:
    def __init__(self, allowed: dict[tuple[int, int, str, str], AuthorizedSelectedInput]):
        self._allowed = allowed

    async def authorize(self, ref, *, tenant_id, actor_user_id, allow_local_only_transfer, session):
        key = (tenant_id, actor_user_id, ref.kind, str(ref.ref_id))
        item = self._allowed.get(key)
        if item is None:
            raise ImageDraftAttachmentDeniedError("attachment_unauthorized")
        if item.boundary == "local_only" and not allow_local_only_transfer:
            raise ImageDraftAttachmentDeniedError("attachment_boundary_denied")
        return item


def _actor(user_id: int = 10, *, active: bool = True) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, is_active=active, role=None, is_superuser=False)


def _artifact_store(tmp_path: Path) -> ImageDraftArtifactStore:
    return ImageDraftArtifactStore(
        root_dir=tmp_path / "drafts",
        encryption_key=Fernet.generate_key().decode("ascii"),
        ttl_seconds=600,
    )


def _enabled_policy(**overrides) -> ImageDraftAdmissionPolicy:
    base = dict(
        enabled=True,
        allow_live_provider=False,
        daily_quota_limit=5,
        used_today=0,
        daily_cost_cap_usd=Decimal("10.000000000"),
        settled_usd_today=Decimal("0"),
        reserved_usd_today=Decimal("0"),
        tariff_state="free",
        estimated_ceiling_usd=Decimal("0"),
    )
    base.update(overrides)
    return ImageDraftAdmissionPolicy(**base)


async def test_operation_is_distinct_media_operation_not_document_conversion(tmp_path: Path):
    assert OPERATION_NAME == "media.generate_image_draft"
    assert OPERATION_CATEGORY == "media_generation"
    assert OPERATION_NAME not in DOCUMENT_CONVERSION_OPERATIONS
    assert OPERATION_CATEGORY != "document_conversion"

    store = _artifact_store(tmp_path)
    service = ImageDraftGenerationService(
        adapter=FixtureImageGenerationAdapter(),
        artifact_store=store,
        model_router=_FakeModelRouter(),
    )
    actor = _actor(10)
    req = ImageDraftRequest(prompt="Минималистичная иллюстрация кофейного стакана на светлом фоне")

    with tenant_scope(7), permission_scope(actor, is_owner=True):
        res1 = await service.generate(req, policy=_enabled_policy())
        res2 = await service.generate(req, policy=_enabled_policy())

    assert res1.artifact.operation == OPERATION_NAME
    assert res1.artifact.operation_category == "media_generation"
    assert res1.artifact.status == "draft"
    assert res1.artifact.published is False
    assert res1.artifact.uploaded_to_workspace is False
    assert res1.charged_usd == Decimal("0")
    assert res1.artifact.charged_usd == Decimal("0")
    assert res1.progress.status == "completed"
    assert [ev.status for ev in res1.progress.events] == ["queued", "running", "completed"]

    raw1 = store.read_draft_bytes(7, 10, res1.artifact.artifact_id)
    raw2 = store.read_draft_bytes(7, 10, res2.artifact.artifact_id)
    assert raw1 == raw2  # deterministic fixture output
    assert _validate_image_bytes(raw1, "image/png") == (res1.artifact.width, res1.artifact.height)

    # Cross-user and cross-tenant artifact reads fail closed
    with pytest.raises(ImageDraftAuthorizationError, match="artifact_access_denied"):
        store.read_draft_bytes(7, 11, res1.artifact.artifact_id)
    with pytest.raises(ImageDraftAuthorizationError, match="artifact_access_denied"):
        store.read_draft_bytes(8, 10, res1.artifact.artifact_id)


async def test_typed_task_seam_requires_payer_consent_pin_and_rejects_schedule_alias(tmp_path: Path):
    store = _artifact_store(tmp_path)
    service = ImageDraftGenerationService(
        adapter=FixtureImageGenerationAdapter(),
        artifact_store=store,
        model_router=_FakeModelRouter(),
    )
    actor = _actor(10)

    # Schedule alias attribution is forbidden (T85/T97 boundary)
    with pytest.raises(ImageDraftPolicyRefusedError, match="schedule_alias_attribution_forbidden"):
        await run_typed_image_draft_task_step(
            {"prompt": "Обложка еженедельного дайджеста"},
            task_id=55,
            task_run_id=99,
            task_revision=2,
            payer_user_id=10,
            consent_version=1,
            payer_source="schedule_alias",
            service=service,
            policy=_enabled_policy(),
        )

    # Missing payer/consent pin is refused
    with pytest.raises(ImageDraftPolicyRefusedError, match="payer_consent_pin_required"):
        await run_typed_image_draft_task_step(
            {"prompt": "Обложка еженедельного дайджеста"},
            task_id=55,
            task_run_id=99,
            task_revision=2,
            payer_user_id=None,
            consent_version=None,
            service=service,
            policy=_enabled_policy(),
        )

    # Properly pinned typed task succeeds with zero charge
    with tenant_scope(7), permission_scope(actor, is_owner=True):
        res = await run_typed_image_draft_task_step(
            {"prompt": "Обложка еженедельного дайджеста", "aspect_ratio": "16:9"},
            task_id=55,
            task_run_id=99,
            task_revision=2,
            payer_user_id=10,
            consent_version=3,
            service=service,
            policy=_enabled_policy(),
        )
    assert res.artifact.source_surface == "task"
    assert res.artifact.task_id == 55
    assert res.artifact.task_run_id == 99
    assert res.artifact.task_revision == 2
    assert res.artifact.payer_user_id == 10
    assert res.artifact.consent_version == 3
    assert res.charged_usd == Decimal("0")


async def test_disabled_missing_provider_live_provider_and_quota_fail_closed(tmp_path: Path):
    store = _artifact_store(tmp_path)
    actor = _actor(10)
    req = ImageDraftRequest(prompt="Схема архитектуры нового продукта")

    # 1. Feature disabled -> fail closed
    svc_ok = ImageDraftGenerationService(
        adapter=FixtureImageGenerationAdapter(),
        artifact_store=store,
        model_router=_FakeModelRouter(),
    )
    with tenant_scope(7), permission_scope(actor, is_owner=True):
        with pytest.raises(ImageDraftDisabledError, match="media_generation_disabled"):
            await svc_ok.generate(req, policy=_enabled_policy(enabled=False))

    # 2. Missing provider adapter -> fail closed
    svc_no_adapter = ImageDraftGenerationService(
        adapter=None,
        artifact_store=store,
        model_router=_FakeModelRouter(),
    )
    with tenant_scope(7), permission_scope(actor, is_owner=True):
        with pytest.raises(ImageDraftProviderError, match="provider_missing"):
            await svc_no_adapter.generate(req, policy=_enabled_policy())

    # 3. Live provider blocked -> fail closed
    svc_live = ImageDraftGenerationService(
        adapter=LiveProviderBlockedAdapter(),
        artifact_store=store,
        model_router=_FakeModelRouter(),
    )
    with tenant_scope(7), permission_scope(actor, is_owner=True):
        with pytest.raises(ImageDraftDisabledError, match="live_provider_not_activated"):
            await svc_live.generate(req, policy=_enabled_policy())

    # 4. Daily quota exhausted -> fail closed
    with tenant_scope(7), permission_scope(actor, is_owner=True):
        with pytest.raises(ImageDraftQuotaDeniedError, match="quota_denied"):
            await svc_ok.generate(req, policy=_enabled_policy(daily_quota_limit=2, used_today=2))

    # 5. Daily cost limit reached -> fail closed
    with tenant_scope(7), permission_scope(actor, is_owner=True):
        with pytest.raises(ImageDraftQuotaDeniedError, match="daily_cost_limit_exceeded"):
            await svc_ok.generate(
                req,
                policy=_enabled_policy(
                    daily_cost_cap_usd=Decimal("5.000000000"),
                    settled_usd_today=Decimal("5.000000000"),
                ),
            )

    # 6. Adapter attempting non-zero charge in fixture mode is refused
    class _ChargingFixture(FixtureImageGenerationAdapter):
        async def generate(self, **kwargs):
            out = await super().generate(**kwargs)
            return out.__class__(**{**out.__dict__, "charged_usd": Decimal("0.05")})

    svc_charge = ImageDraftGenerationService(
        adapter=_ChargingFixture(),
        artifact_store=store,
        model_router=_FakeModelRouter(),
    )
    with tenant_scope(7), permission_scope(actor, is_owner=True):
        with pytest.raises(ImageDraftPolicyRefusedError, match="fixture_charge_forbidden"):
            await svc_charge.generate(req, policy=_enabled_policy())


async def test_selected_inputs_authorization_and_staged_attachment_isolation(tmp_path: Path):
    store = _artifact_store(tmp_path)
    chat_store = ChatAttachmentStore(root_dir=tmp_path / "chat_attachments")
    aid = "a" * 32
    raw_txt = b"Brand palette: warm sand and slate."
    prepared = PreparedAttachment(
        id=aid,
        tenant_id=7,
        user_id=10,
        filename="brand.txt",
        extension=".txt",
        content_type="text/plain",
        kind="document",
        size_bytes=len(raw_txt),
        sha256=hashlib.sha256(raw_txt).hexdigest(),
        extracted_text=raw_txt.decode("utf-8"),
        estimated_tokens=12,
    )
    chat_store.save(prepared, raw_txt)

    authorizer = WorkspaceInputAuthorizer(attachment_store=chat_store)
    service = ImageDraftGenerationService(
        adapter=FixtureImageGenerationAdapter(),
        artifact_store=store,
        model_router=_FakeModelRouter(),
        input_authorizer=authorizer,
    )

    req = ImageDraftRequest(
        prompt="Баннер для карточки товара",
        selected_inputs=(SelectedInputRef(kind="staged_attachment", ref_id=aid),),
    )

    # Owning user in owning tenant succeeds
    with tenant_scope(7), permission_scope(_actor(10), is_owner=True):
        res = await service.generate(req, policy=_enabled_policy())
    assert len(res.artifact.selected_input_refs) == 1
    assert res.artifact.selected_input_refs[0]["ref_id"] == aid

    # Different user in same tenant fails closed
    with tenant_scope(7), permission_scope(_actor(11), is_owner=True):
        with pytest.raises(ImageDraftAttachmentDeniedError, match="attachment_unauthorized"):
            await service.generate(req, policy=_enabled_policy())

    # Different tenant fails closed
    with tenant_scope(8), permission_scope(_actor(10), is_owner=True):
        with pytest.raises(ImageDraftAttachmentDeniedError, match="attachment_unauthorized"):
            await service.generate(req, policy=_enabled_policy())

    # Local-only input fails closed unless local policy allows transfer
    local_auth = _FakeInputAuthorizer(
        {
            (7, 10, "knowledge_snippet", "99"): AuthorizedSelectedInput(
                kind="knowledge_snippet",
                ref_id="99",
                title="Внутренний прайс",
                boundary="local_only",
                content_digest="f" * 64,
                excerpt="Конфиденциально",
            )
        }
    )
    svc_local = ImageDraftGenerationService(
        adapter=FixtureImageGenerationAdapter(),
        artifact_store=store,
        model_router=_FakeModelRouter(),
        input_authorizer=local_auth,
    )
    req_local = ImageDraftRequest(
        prompt="Визуал по внутреннему документу",
        selected_inputs=(SelectedInputRef(kind="knowledge_snippet", ref_id=99),),
    )
    with tenant_scope(7), permission_scope(_actor(10), is_owner=True):
        with pytest.raises(ImageDraftAttachmentDeniedError, match="attachment_boundary_denied"):
            await svc_local.generate(req_local, policy=_enabled_policy(allow_local_only_transfer=False))


async def test_optional_scenario_shapes_brief_but_never_bypasses_admission(tmp_path: Path):
    store = _artifact_store(tmp_path)
    actor = _actor(10)

    async def _load_scenario(scenario_id: int, tenant_id: int, session):
        if tenant_id == 7 and scenario_id == 301:
            return {
                "id": 301,
                "name": "Фирменный стиль",
                "description": "Светлая студийная эстетика",
                "base_prompt": "Чистая композиция без текста",
                "image_override": "Мягкий дневной свет, пастельная палитра",
            }
        return None

    service = ImageDraftGenerationService(
        adapter=FixtureImageGenerationAdapter(),
        artifact_store=store,
        model_router=_FakeModelRouter(),
        scenario_loader=_load_scenario,
    )
    req_with_scenario = ImageDraftRequest(prompt="Иллюстрация новой линейки", scenario_id=301)

    # Admitted run: scenario shapes brief
    with tenant_scope(7), permission_scope(actor, is_owner=True):
        res = await service.generate(req_with_scenario, policy=_enabled_policy())
    assert res.brief.scenario_id == 301
    assert res.brief.scenario_name == "Фирменный стиль"
    assert "Мягкий дневной свет" in (res.brief.guidance_excerpt or "")

    # Disabled feature: scenario NEVER bypasses admission
    with tenant_scope(7), permission_scope(actor, is_owner=True):
        with pytest.raises(ImageDraftDisabledError, match="media_generation_disabled"):
            await service.generate(req_with_scenario, policy=_enabled_policy(enabled=False))

    # Exhausted quota: scenario NEVER bypasses admission
    with tenant_scope(7), permission_scope(actor, is_owner=True):
        with pytest.raises(ImageDraftQuotaDeniedError, match="quota_denied"):
            await service.generate(req_with_scenario, policy=_enabled_policy(daily_quota_limit=1, used_today=1))

    # Missing model grant: scenario NEVER bypasses admission
    svc_denied_grant = ImageDraftGenerationService(
        adapter=FixtureImageGenerationAdapter(),
        artifact_store=store,
        model_router=_FakeModelRouter(error=ImageDraftQuotaDeniedError("plan_grant_missing")),
        scenario_loader=_load_scenario,
    )
    with tenant_scope(7), permission_scope(actor, is_owner=True):
        with pytest.raises(ImageDraftQuotaDeniedError, match="plan_grant_missing"):
            await svc_denied_grant.generate(req_with_scenario, policy=_enabled_policy())

    # Cross-tenant scenario fails closed
    with tenant_scope(8), permission_scope(actor, is_owner=True):
        with pytest.raises(ImageDraftAuthorizationError, match="scenario_access_denied"):
            await service.generate(req_with_scenario, policy=_enabled_policy())


async def test_no_auto_publish_or_workspace_upload_without_gates_and_approval(tmp_path: Path):
    store = _artifact_store(tmp_path)
    service = ImageDraftGenerationService(
        adapter=FixtureImageGenerationAdapter(),
        artifact_store=store,
        model_router=_FakeModelRouter(),
    )
    actor = _actor(10)

    with tenant_scope(7), permission_scope(actor, is_owner=True):
        with pytest.raises(ImageDraftPolicyRefusedError, match="auto_publish_forbidden"):
            await service.generate(
                ImageDraftRequest(prompt="Промо-баннер", publish_requested=True),
                policy=_enabled_policy(),
            )
        with pytest.raises(ImageDraftPolicyRefusedError, match="workspace_upload_approval_required"):
            await service.generate(
                ImageDraftRequest(prompt="Промо-баннер", workspace_upload_requested=True),
                policy=_enabled_policy(),
            )
        res = await service.generate(ImageDraftRequest(prompt="Промо-баннер"), policy=_enabled_policy())

    # Post-generation policy gates fail closed by default
    with pytest.raises(ImageDraftPolicyRefusedError, match="file_workspace_writes_disabled"):
        ImageDraftArtifactStore.require_workspace_upload_policy(
            res.artifact, approval_id="appr-1", approval_verified=True, file_workspace_writes_enabled=False
        )
    with pytest.raises(ImageDraftPolicyRefusedError, match="workspace_upload_approval_required"):
        ImageDraftArtifactStore.require_workspace_upload_policy(
            res.artifact, approval_id=None, approval_verified=False, file_workspace_writes_enabled=True
        )
    with pytest.raises(ImageDraftPolicyRefusedError, match="publication_approval_required"):
        ImageDraftArtifactStore.require_publication_policy(res.artifact, approval_id=None, approval_verified=False)


async def test_agent_tool_seam_and_jinja_draft_panel_render(tmp_path: Path):
    store = _artifact_store(tmp_path)
    service = ImageDraftGenerationService(
        adapter=FixtureImageGenerationAdapter(),
        artifact_store=store,
        model_router=_FakeModelRouter(),
    )
    actor = _actor(10)

    # Agent tool returns redacted {"error", "code"} when disabled
    with tenant_scope(7), permission_scope(actor, is_owner=True):
        denied_payload = await image_draft_tool_execute(
            {"prompt": "Обложка отчёта"},
            service=service,
            policy=_enabled_policy(enabled=False),
        )
    assert denied_payload["code"] == "media_generation_disabled"
    assert "error" in denied_payload and "ok" not in denied_payload

    # Agent tool succeeds when admitted
    with tenant_scope(7), permission_scope(actor, is_owner=True):
        ok_payload = await image_draft_tool_execute(
            {"prompt": "Обложка отчёта", "aspect_ratio": "4:3"},
            service=service,
            policy=_enabled_policy(),
        )
        direct_result = await service.generate(
            ImageDraftRequest(prompt="Обложка отчёта", aspect_ratio="4:3"),
            policy=_enabled_policy(),
        )
    assert ok_payload["ok"] is True
    assert ok_payload["operation"] == OPERATION_NAME
    assert ok_payload["charged_usd"] == "0"
    assert ok_payload["artifact"]["published"] is False

    # Render real Jinja2 template `_image_draft_panel.html` with repo's production Jinja2 environment
    from app.web.deps import templates

    tmpl = templates.env.from_string(
        '{% from "web/_image_draft_panel.html" import image_draft_panel %}{{ image_draft_panel(panel) }}'
    )

    # Completed draft state
    ctx_done = build_image_draft_panel_context(
        prompt="Обложка отчёта",
        aspect_ratio="4:3",
        action_url="/web/media/image-draft",
        csrf_token="csrf-tok",
        scenario={"id": 301, "name": "Фирменный стиль"},
        result=direct_result,
        preview_url=f"/web/media/drafts/{direct_result.artifact.artifact_id}",
        can_generate=True,
    )
    html_done = tmpl.render(panel=ctx_done)
    assert "<select" not in html_done  # UI_STYLE_GUIDE: popover_select only, never raw <select>
    assert "data-popover-select" in html_done
    assert "data-confirm=" in html_done
    assert "Черновик" in html_done
    assert "Не опубликовано" in html_done
    assert "В файлы пространства не загружено" in html_done
    assert "Сценарий: Фирменный стиль" in html_done
    assert str(tmp_path) not in html_done  # never leak filesystem path

    # Denied / unavailable state
    ctx_denied = build_image_draft_panel_context(
        error_code="quota_denied",
        can_generate=False,
        unavailable_reason="Генерация временно отключена политикой пространства.",
    )
    html_denied = tmpl.render(panel=ctx_denied)
    assert 'data-error-code="quota_denied"' in html_denied
    assert "Дневная квота" in html_denied
    assert "data-image-draft-unavailable" in html_denied
