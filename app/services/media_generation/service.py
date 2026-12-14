"""Fail-closed typed media generation service (`media.generate_image_draft`, P22-T95).

Reuses:
- Model catalog & output capability (`LLMModel.operation_capabilities` containing `image_generation`)
- Workspace plan/catalog grants (`CatalogGrantResolver` + `DispatchRequest`/`DispatchContext`)
- Cost limits & budget admission (`reservation_plan`, `require_capacity`, `resolved_daily_cost_limit`)
- Encrypted owner-scoped artifact lifecycle (`ImageDraftArtifactStore` over `AttachmentSpool`)
- Explicit selected optional input re-authorization (`ChatAttachmentStore`, `KnowledgeSnippet`, `KnowledgeDocument`)

An optional scenario may shape the brief strictly AFTER every admission gate succeeds;
it can never bypass feature enablement, model grants, quota/cost caps, or input checks.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Protocol

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.permissions import get_current_user, has_permission
from app.core.tenant_context import current_tenant_id
from app.services.ai.budget_admission import (
    BudgetAdmissionDenied,
    BudgetAdmissionUnavailable,
    exact_usd,
    require_capacity,
    reservation_plan,
)
from app.services.ai.catalog_grants import CatalogGrantResolver
from app.services.ai.dispatch_seam import (
    FUNDING_CLASS_PLATFORM,
    DispatchContext,
    DispatchDenial,
    DispatchGrant,
    DispatchRequest,
)
from app.services.chat_attachments import ChatAttachmentStore
from app.services.media_generation.adapter import FixtureImageGenerationAdapter, ImageGenerationAdapter
from app.services.media_generation.artifacts import ImageDraftArtifactStore
from app.services.media_generation.contracts import (
    MAX_SCENARIO_GUIDANCE_CHARS,
    OPERATION_CATEGORY,
    OPERATION_NAME,
    REQUIRED_GRANT_CAPABILITY,
    REQUIRED_MODEL_OPERATION_CAPABILITY,
    AuthorizedSelectedInput,
    ImageDraftArtifact,
    ImageDraftAttachmentDeniedError,
    ImageDraftAuthorizationError,
    ImageDraftDisabledError,
    ImageDraftError,
    ImageDraftPolicyRefusedError,
    ImageDraftProgress,
    ImageDraftProviderError,
    ImageDraftQuotaDeniedError,
    ImageDraftRequest,
    ImageDraftResult,
    ProgressEvent,
    SelectedInputRef,
    ShapedImageBrief,
)
from app.services.tenancy.resolver import resolved_daily_cost_limit
from app.types import ActionType

_ALLOWED_ACL_SCOPES = frozenset({"public", "team", "workspace"})


@dataclass(frozen=True)
class ImageDraftAdmissionPolicy:
    """Explicit server-side admission policy for `media.generate_image_draft`."""

    enabled: bool = False
    allow_live_provider: bool = False
    daily_quota_limit: int | None = None
    used_today: int = 0
    daily_cost_cap_usd: Decimal | None = None
    settled_usd_today: Decimal = Decimal("0")
    reserved_usd_today: Decimal = Decimal("0")
    unbounded_count: int = 0
    tariff_state: str = "free"
    estimated_ceiling_usd: Decimal = Decimal("0")
    bound_version: str | None = None
    allow_local_only_transfer: bool = False


@dataclass(frozen=True)
class ResolvedImageModel:
    model_id: int
    model_identifier: str
    catalog_id: str
    model_row: Any


class ModelRouterProtocol(Protocol):
    async def resolve_model(
        self,
        *,
        tenant_id: int,
        actor_user_id: int,
        requested_model_id: int | None,
        has_media_inputs: bool,
        session: Any,
    ) -> ResolvedImageModel: ...


class InputAuthorizerProtocol(Protocol):
    async def authorize(
        self,
        ref: SelectedInputRef,
        *,
        tenant_id: int,
        actor_user_id: int,
        allow_local_only_transfer: bool,
        session: Any,
    ) -> AuthorizedSelectedInput: ...


ScenarioLoader = Callable[[int, int, Any], Awaitable[dict[str, Any] | None]]


def _has_image_generation_capability(model_row: Any) -> bool:
    op_caps = getattr(model_row, "operation_capabilities", None) or []
    return isinstance(op_caps, (list, tuple, set, frozenset)) and REQUIRED_MODEL_OPERATION_CAPABILITY in op_caps


class DatabaseImageModelRouter:
    """Routes eligible `image_generation` models through `CatalogGrantResolver`."""

    def __init__(self, *, grant_resolver_factory: Callable[[Any], Any] | None = None) -> None:
        self._grant_resolver_factory = grant_resolver_factory or (lambda session: CatalogGrantResolver(session))

    async def resolve_model(
        self,
        *,
        tenant_id: int,
        actor_user_id: int,
        requested_model_id: int | None,
        has_media_inputs: bool,
        session: Any,
    ) -> ResolvedImageModel:
        if session is None:
            raise ImageDraftProviderError("provider_missing", "Model routing requires a database session or router.")

        from app.models import LLMCatalog, LLMModel, LLMProvider

        stmt = (
            select(LLMModel)
            .options(selectinload(LLMModel.provider))
            .join(
                LLMProvider,
                (LLMProvider.id == LLMModel.provider_id) & (LLMProvider.catalog_id == LLMModel.catalog_id),
            )
            .join(LLMCatalog, LLMCatalog.id == LLMModel.catalog_id)
            .where(
                LLMModel.is_active.is_(True),
                LLMProvider.is_active.is_(True),
                LLMCatalog.is_active.is_(True),
            )
            .order_by(LLMModel.is_default.desc(), LLMModel.id.asc())
        )
        if requested_model_id is not None:
            stmt = stmt.where(LLMModel.id == requested_model_id)

        rows = list((await session.scalars(stmt)).all())
        if not rows:
            raise ImageDraftProviderError("provider_missing", "No active image generation model is configured.")

        if requested_model_id is not None:
            candidate = rows[0]
            if not _has_image_generation_capability(candidate):
                raise ImageDraftProviderError(
                    "model_capability_unfit",
                    "Selected model does not declare image_generation operation capability.",
                )
            candidates = [candidate]
        else:
            candidates = [row for row in rows if _has_image_generation_capability(row)]
            if not candidates:
                raise ImageDraftProviderError(
                    "model_capability_unfit",
                    "No active model supports image_generation output capability.",
                )

        from app.services.tenancy.service_plan_policy import resolve_holder_context

        try:
            holder = await resolve_holder_context(session, tenant_id, actor_user_id, lock_holder=False)
        except Exception:
            raise ImageDraftQuotaDeniedError(
                "plan_grant_missing",
                "Workspace plan holder could not be verified.",
            ) from None

        grant_resolver = self._grant_resolver_factory(session)
        last_denial: DispatchDenial | None = None
        for model_row in candidates:
            dispatch_req = DispatchRequest(
                model=model_row,
                purpose=OPERATION_CATEGORY,
                stage="image_draft",
                requires_capabilities=frozenset({REQUIRED_GRANT_CAPABILITY}),
                has_media=has_media_inputs,
            )
            dispatch_ctx = DispatchContext(
                actor_user_id=actor_user_id,
                tenant_id=tenant_id,
                plan_holder_user_id=holder.plan_holder_user_id,
                plan_policy_version=holder.plan_policy_version,
                workspace_plan=holder,
                funding_class=FUNDING_CLASS_PLATFORM,
            )
            try:
                grant: DispatchGrant = await grant_resolver.resolve(dispatch_req, dispatch_ctx)
            except DispatchDenial as exc:
                last_denial = exc
                continue
            return ResolvedImageModel(
                model_id=int(model_row.id),
                model_identifier=str(model_row.model_id),
                catalog_id=str(grant.catalog_id),
                model_row=model_row,
            )

        code = last_denial.code if last_denial is not None else "plan_grant_missing"
        raise ImageDraftQuotaDeniedError(code, "Workspace plan does not grant an eligible image generation model.")


class WorkspaceInputAuthorizer:
    """Server-side fail-closed re-authorization for explicitly selected optional inputs."""

    def __init__(self, *, attachment_store: ChatAttachmentStore | None = None) -> None:
        self._attachment_store = attachment_store

    async def authorize(
        self,
        ref: SelectedInputRef,
        *,
        tenant_id: int,
        actor_user_id: int,
        allow_local_only_transfer: bool,
        session: Any,
    ) -> AuthorizedSelectedInput:
        if ref.kind == "staged_attachment":
            store = self._attachment_store
            if store is None:
                raise ImageDraftAttachmentDeniedError("attachment_unauthorized")
            try:
                staged = store.get(tenant_id=tenant_id, user_id=actor_user_id, attachment_id=str(ref.ref_id))
            except Exception:
                raise ImageDraftAttachmentDeniedError("attachment_unauthorized") from None
            if staged is None or staged.tenant_id != tenant_id or staged.user_id != actor_user_id:
                raise ImageDraftAttachmentDeniedError("attachment_unauthorized")
            excerpt = str(staged.extracted_text or staged.filename or "")[:240]
            digest = str(staged.sha256 or hashlib.sha256(excerpt.encode("utf-8")).hexdigest())
            return AuthorizedSelectedInput(
                kind=ref.kind,
                ref_id=str(ref.ref_id),
                title=str(staged.filename or "attachment")[:120],
                boundary="cloud",
                content_digest=digest,
                excerpt=excerpt,
            )

        if session is None:
            raise ImageDraftAttachmentDeniedError("attachment_unauthorized")

        try:
            obj_id = int(ref.ref_id)
        except (TypeError, ValueError):
            raise ImageDraftAttachmentDeniedError("attachment_invalid") from None

        if ref.kind == "knowledge_snippet":
            from app.models import KnowledgeSnippet

            snippet = await session.scalar(
                select(KnowledgeSnippet).where(
                    KnowledgeSnippet.tenant_id == tenant_id,
                    KnowledgeSnippet.id == obj_id,
                )
            )
            if snippet is None:
                raise ImageDraftAttachmentDeniedError("attachment_unauthorized")
            acl = (getattr(snippet, "acl_scope", None) or "").strip().lower()
            if acl not in _ALLOWED_ACL_SCOPES:
                raise ImageDraftAttachmentDeniedError("attachment_unauthorized")
            boundary = (getattr(snippet, "data_boundary", None) or "local_only").strip().lower()
            if boundary == "local_only" and not allow_local_only_transfer:
                raise ImageDraftAttachmentDeniedError(
                    "attachment_boundary_denied",
                    "Local-only evidence cannot be transferred into image generation without local policy.",
                )
            excerpt = str(getattr(snippet, "excerpt", "") or "")[:240]
            digest = hashlib.sha256(f"{snippet.id}:{snippet.revision_hash}".encode("utf-8")).hexdigest()
            return AuthorizedSelectedInput(
                kind=ref.kind,
                ref_id=str(snippet.id),
                title=str(getattr(snippet, "title", "") or f"snippet:{snippet.id}")[:120],
                boundary=boundary,
                content_digest=digest,
                excerpt=excerpt,
            )

        if ref.kind == "knowledge_document":
            from app.models import KnowledgeDocument

            doc = await session.scalar(
                select(KnowledgeDocument).where(
                    KnowledgeDocument.tenant_id == tenant_id,
                    KnowledgeDocument.id == obj_id,
                )
            )
            if doc is None:
                raise ImageDraftAttachmentDeniedError("attachment_unauthorized")
            acl = (getattr(doc, "acl_scope", None) or "").strip().lower()
            owner_id = getattr(doc, "owner_user_id", None)
            if acl not in _ALLOWED_ACL_SCOPES and owner_id != actor_user_id:
                raise ImageDraftAttachmentDeniedError("attachment_unauthorized")
            boundary = (getattr(doc, "data_boundary", None) or "local_only").strip().lower()
            if boundary == "local_only" and not allow_local_only_transfer:
                raise ImageDraftAttachmentDeniedError(
                    "attachment_boundary_denied",
                    "Local-only documents cannot be transferred into image generation without local policy.",
                )
            title = str(getattr(doc, "title", "") or f"document:{doc.id}")[:120]
            digest = hashlib.sha256(f"doc:{doc.id}:{title}".encode("utf-8")).hexdigest()
            return AuthorizedSelectedInput(
                kind=ref.kind,
                ref_id=str(doc.id),
                title=title,
                boundary=boundary,
                content_digest=digest,
                excerpt=title,
            )

        raise ImageDraftAttachmentDeniedError("attachment_invalid")


async def _default_scenario_loader(scenario_id: int, tenant_id: int, session: Any) -> dict[str, Any] | None:
    if session is None:
        return None
    from app.models import AgentScenario

    row = await session.scalar(
        select(AgentScenario).where(
            AgentScenario.tenant_id == tenant_id,
            AgentScenario.id == scenario_id,
            AgentScenario.is_active.is_(True),
        )
    )
    if row is None:
        return None
    media_overrides = getattr(row, "media_overrides", None) or {}
    image_override = media_overrides.get("image") if isinstance(media_overrides, dict) else None
    return {
        "id": int(row.id),
        "name": str(getattr(row, "name", "") or "")[:120],
        "description": str(getattr(row, "description", "") or "")[:240],
        "base_prompt": str(getattr(row, "base_prompt", "") or "")[:MAX_SCENARIO_GUIDANCE_CHARS],
        "image_override": str(image_override or "")[:MAX_SCENARIO_GUIDANCE_CHARS],
    }


class ImageDraftGenerationService:
    """Orchestrates fail-closed admission, optional scenario shaping, and artifact storage."""

    def __init__(
        self,
        *,
        adapter: ImageGenerationAdapter | None = None,
        artifact_store: ImageDraftArtifactStore | None = None,
        model_router: ModelRouterProtocol | None = None,
        input_authorizer: InputAuthorizerProtocol | None = None,
        scenario_loader: ScenarioLoader | None = None,
    ) -> None:
        self._adapter = adapter
        self._artifact_store = artifact_store
        self._model_router = model_router or DatabaseImageModelRouter()
        self._input_authorizer = input_authorizer or WorkspaceInputAuthorizer()
        self._scenario_loader = scenario_loader or _default_scenario_loader

    async def generate(
        self,
        request: ImageDraftRequest,
        *,
        policy: ImageDraftAdmissionPolicy,
        session: Any = None,
        artifact_store: ImageDraftArtifactStore | None = None,
    ) -> ImageDraftResult:
        """Execute `media.generate_image_draft` with strict ordered admission gates."""
        events: list[ProgressEvent] = [ProgressEvent(status="queued", code="admission_started")]

        # Gate 1: Never auto-publish or auto-upload without separate approval gates.
        if request.publish_requested:
            raise ImageDraftPolicyRefusedError(
                "auto_publish_forbidden",
                "Generated image drafts cannot be automatically published.",
            )
        if request.workspace_upload_requested:
            raise ImageDraftPolicyRefusedError(
                "workspace_upload_approval_required",
                "Workspace upload requires existing file-workspace gates and separate approval.",
            )

        # Gate 2: Feature enablement and provider availability (fail closed).
        if not policy.enabled:
            raise ImageDraftDisabledError("media_generation_disabled", "Image draft generation is disabled.")
        if self._adapter is None:
            raise ImageDraftProviderError("provider_missing", "No image generation adapter is configured.")
        if self._adapter.provider_mode != "fixture" and not policy.allow_live_provider:
            raise ImageDraftDisabledError(
                "live_provider_not_activated",
                "Live image provider calls require separate activation and approval.",
            )
        if not self._adapter.is_available:
            raise ImageDraftProviderError("provider_unavailable", "Image generation adapter is unavailable.")

        # Gate 3: Active tenant, authenticated actor, and workspace permissions.
        tenant_id = current_tenant_id()
        if type(tenant_id) is not int or tenant_id <= 0:
            raise ImageDraftAuthorizationError("tenant_unresolved")
        actor = get_current_user()
        actor_id = getattr(actor, "id", None)
        if actor is None or not getattr(actor, "is_active", False) or type(actor_id) is not int or actor_id <= 0:
            raise ImageDraftAuthorizationError("actor_unresolved")

        if request.attribution.source_surface == "task":
            allowed_surface = has_permission(actor, "plannertask", ActionType.UPDATE) or has_permission(
                actor, "plannertask", ActionType.CREATE
            )
        else:
            allowed_surface = has_permission(actor, "plannertask", ActionType.CREATE) or has_permission(
                actor, "agentscenario", ActionType.VIEW
            )
        if not allowed_surface:
            raise ImageDraftAuthorizationError("permission_denied")

        # Verify T85 task/run pin belongs to this tenant when executing from a typed task.
        if request.attribution.task_run_id is not None and session is not None:
            from app.models.planner import TaskRun

            pinned_run = await session.scalar(
                select(TaskRun).where(
                    TaskRun.tenant_id == tenant_id,
                    TaskRun.id == request.attribution.task_run_id,
                    TaskRun.task_id == request.attribution.task_id,
                    TaskRun.revision == request.attribution.task_revision,
                )
            )
            if pinned_run is None:
                raise ImageDraftAuthorizationError("task_run_pin_unauthorized")

        # Gate 4: Model routing + workspace plan/catalog grants (image_generation capability).
        resolved_model = await self._model_router.resolve_model(
            tenant_id=tenant_id,
            actor_user_id=actor_id,
            requested_model_id=request.model_id,
            has_media_inputs=bool(request.selected_inputs),
            session=session,
        )

        # Gate 5: Quota & daily cost limit admission (reusing budget_admission primitives).
        await self._check_quota_and_cost_limits(policy=policy, tenant_id=tenant_id, session=session)

        # Gate 6: Re-authorize EVERY explicitly selected optional input server-side.
        authorized_inputs: list[AuthorizedSelectedInput] = []
        for ref in request.selected_inputs:
            authorized = await self._input_authorizer.authorize(
                ref,
                tenant_id=tenant_id,
                actor_user_id=actor_id,
                allow_local_only_transfer=policy.allow_local_only_transfer,
                session=session,
            )
            authorized_inputs.append(authorized)

        # Gate 7: Optional scenario brief shaping — ONLY AFTER all admission gates passed.
        brief = await self._shape_brief(
            request=request,
            authorized_inputs=authorized_inputs,
            tenant_id=tenant_id,
            actor=actor,
            session=session,
        )

        # Step 8: Deterministic generation & encrypted owner-scoped artifact storage.
        events.append(ProgressEvent(status="running", code="adapter_invoked"))
        try:
            output = await self._adapter.generate(
                tenant_id=tenant_id,
                model_identifier=resolved_model.model_identifier,
                aspect_ratio=request.aspect_ratio,
                brief=brief,
            )
        except ImageDraftError:
            raise
        except Exception:
            raise ImageDraftProviderError("provider_generation_failed") from None

        if self._adapter.provider_mode == "fixture" and output.charged_usd != Decimal("0"):
            raise ImageDraftPolicyRefusedError("fixture_charge_forbidden")

        store = artifact_store or self._artifact_store
        if store is None:
            raise ImageDraftProviderError("artifact_store_unavailable")

        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=store.ttl_seconds)
        artifact_id = f"imgdraft_{secrets.token_hex(12)}"
        digest = hashlib.sha256(output.raw_bytes).hexdigest()
        effective_payer = request.attribution.payer_user_id or actor_id

        artifact = ImageDraftArtifact(
            artifact_id=artifact_id,
            tenant_id=tenant_id,
            owner_user_id=actor_id,
            operation=OPERATION_NAME,
            operation_category=OPERATION_CATEGORY,
            mime_type=output.mime_type,
            width=output.width,
            height=output.height,
            size_bytes=len(output.raw_bytes),
            sha256=digest,
            provider_mode=output.provider_mode,
            model_id=resolved_model.model_id,
            model_identifier=resolved_model.model_identifier,
            catalog_id=resolved_model.catalog_id,
            created_at=now.isoformat(),
            expires_at=expires.isoformat(),
            status="draft",
            published=False,
            uploaded_to_workspace=False,
            charged_usd=output.charged_usd,
            source_surface=request.attribution.source_surface,
            task_id=request.attribution.task_id,
            task_run_id=request.attribution.task_run_id,
            task_revision=request.attribution.task_revision,
            payer_user_id=effective_payer,
            consent_version=request.attribution.consent_version,
            scenario_id=brief.scenario_id,
            selected_input_refs=brief.input_refs,
        )
        stored = store.store_draft(artifact, output.raw_bytes)
        events.append(ProgressEvent(status="completed", code="draft_artifact_stored"))
        progress = ImageDraftProgress(status="completed", events=tuple(events))
        return ImageDraftResult(
            artifact=stored,
            progress=progress,
            brief=brief,
            provider_mode=output.provider_mode,
            charged_usd=output.charged_usd,
        )

    async def _check_quota_and_cost_limits(
        self,
        *,
        policy: ImageDraftAdmissionPolicy,
        tenant_id: int,
        session: Any,
    ) -> None:
        if policy.daily_quota_limit is not None:
            if policy.daily_quota_limit <= 0 or policy.used_today >= policy.daily_quota_limit:
                raise ImageDraftQuotaDeniedError("quota_denied", "Daily image draft quota is exhausted.")

        cap = policy.daily_cost_cap_usd
        if cap is None and session is not None:
            from app.models import Tenant

            tenant = await session.get(Tenant, tenant_id)
            if tenant is not None:
                raw_limit = resolved_daily_cost_limit(tenant)
                if raw_limit > 0:
                    cap = Decimal(str(raw_limit)).quantize(Decimal("0.000000001"))

        if cap is not None:
            try:
                cap = exact_usd(cap)
            except ValueError:
                raise ImageDraftQuotaDeniedError("daily_cost_limit_invalid") from None
            if cap == Decimal("0"):
                raise ImageDraftQuotaDeniedError("daily_cost_limit_exceeded", "Workspace daily cost cap is zero.")

        try:
            plan = reservation_plan(
                {"tariff_state": policy.tariff_state},
                ceiling_usd=policy.estimated_ceiling_usd,
                bound_version=policy.bound_version,
            )
            require_capacity(
                cap,
                exact_usd(policy.settled_usd_today),
                exact_usd(policy.reserved_usd_today),
                policy.unbounded_count,
                plan,
            )
        except (BudgetAdmissionDenied, BudgetAdmissionUnavailable, ValueError):
            raise ImageDraftQuotaDeniedError(
                "daily_cost_limit_exceeded",
                "Workspace daily cost cap or budget admission policy refused this generation.",
            ) from None

        if cap is not None and policy.settled_usd_today + policy.reserved_usd_today >= cap:
            raise ImageDraftQuotaDeniedError(
                "daily_cost_limit_exceeded",
                "Workspace daily cost limit has already been reached.",
            )

    async def _shape_brief(
        self,
        *,
        request: ImageDraftRequest,
        authorized_inputs: list[AuthorizedSelectedInput],
        tenant_id: int,
        actor: Any,
        session: Any,
    ) -> ShapedImageBrief:
        scenario_id: int | None = None
        scenario_name: str | None = None
        guidance_excerpt: str | None = None

        if request.scenario_id is not None:
            if not has_permission(actor, "agentscenario", ActionType.VIEW):
                raise ImageDraftAuthorizationError("scenario_access_denied")
            loaded = await self._scenario_loader(request.scenario_id, tenant_id, session)
            if not loaded:
                raise ImageDraftAuthorizationError("scenario_access_denied")
            scenario_id = int(loaded["id"])
            scenario_name = str(loaded.get("name") or "")[:120] or None
            parts = [
                str(loaded.get("image_override") or "").strip(),
                str(loaded.get("base_prompt") or "").strip(),
                str(loaded.get("description") or "").strip(),
            ]
            combined = " ".join(part for part in parts if part)[:MAX_SCENARIO_GUIDANCE_CHARS].strip()
            guidance_excerpt = combined or None

        input_refs = tuple(
            {
                "kind": item.kind,
                "ref_id": item.ref_id,
                "title": item.title,
                "boundary": item.boundary,
                "digest": item.content_digest[:16],
            }
            for item in authorized_inputs
        )
        digest_material = "|".join(
            [
                request.prompt,
                str(scenario_id or ""),
                guidance_excerpt or "",
                *(f"{item.kind}:{item.ref_id}:{item.content_digest}" for item in authorized_inputs),
            ]
        )
        brief_sha256 = hashlib.sha256(digest_material.encode("utf-8")).hexdigest()
        return ShapedImageBrief(
            prompt_text=request.prompt,
            scenario_id=scenario_id,
            scenario_name=scenario_name,
            guidance_excerpt=guidance_excerpt,
            input_refs=input_refs,
            brief_sha256=brief_sha256,
        )


def build_default_fixture_service(
    *,
    artifact_store: ImageDraftArtifactStore | None = None,
    adapter: ImageGenerationAdapter | None = None,
    model_router: ModelRouterProtocol | None = None,
    input_authorizer: InputAuthorizerProtocol | None = None,
    scenario_loader: ScenarioLoader | None = None,
) -> ImageDraftGenerationService:
    """Factory wiring the offline fixture adapter and owner-scoped artifact store."""
    return ImageDraftGenerationService(
        adapter=adapter if adapter is not None else FixtureImageGenerationAdapter(),
        artifact_store=artifact_store,
        model_router=model_router,
        input_authorizer=input_authorizer,
        scenario_loader=scenario_loader,
    )
