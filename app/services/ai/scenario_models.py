"""Single-model eligibility, media filtering, and auto-substitution for scenarios."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from app.services.ai.model_suitability import is_classifier_like, never_succeeded


def _parse_capabilities(model: Any) -> set[str]:
    if isinstance(model, dict):
        raw_caps = model.get("capabilities")
        raw_type = model.get("model_type") or ""
        raw_inputs = model.get("input_capabilities") or ()
    else:
        raw_caps = getattr(model, "capabilities", None)
        raw_type = getattr(model, "model_type", None) or ""
        raw_inputs = getattr(model, "input_capabilities", None) or ()
    caps: set[str] = set()
    if raw_caps:
        caps.update(str(c).strip().lower() for c in raw_caps if str(c).strip())
    elif raw_type:
        caps.update(str(c).strip().lower() for c in str(raw_type).split(",") if str(c).strip())
    for inp in raw_inputs:
        val = str(inp).strip().lower()
        if val in {"text", "image", "video", "audio"}:
            caps.add(val)
    return caps


def classify_model_media(model: Any) -> dict[str, Any]:
    """Classify a model's text/image/video support and priority tier."""
    caps = _parse_capabilities(model)
    supports_text = "text" in caps or not caps
    supports_image = "image" in caps
    supports_video = "video" in caps
    if supports_image and supports_video:
        media_tier = 3
        capability_label = "Текст, фото и видео"
    elif supports_image:
        media_tier = 2
        capability_label = "Текст и фото (без видео)"
    elif supports_video:
        media_tier = 1
        capability_label = "Текст и видео (без фото)"
    else:
        media_tier = 0
        capability_label = "Только текст"
    return {
        "supports_text": supports_text,
        "supports_image": supports_image,
        "supports_video": supports_video,
        "supports_media": supports_image or supports_video,
        "media_tier": media_tier,
        "capability_label": capability_label,
    }


def _model_dict(model: Any, *, source: str, source_label: str) -> dict[str, Any]:
    provider = getattr(model, "provider", None)
    media_info = classify_model_media(model)
    use_count = int(getattr(model, "use_count", 0) or 0)
    fail_count = int(getattr(model, "fail_count", 0) or 0)
    last_used = getattr(model, "last_used_at", None)
    return {
        "id": int(model.id),
        "name": str(model.name),
        "model_id": str(model.model_id),
        "provider_name": str(getattr(provider, "name", "") or "Провайдер"),
        "source": source,
        "source_label": source_label,
        "is_active": bool(getattr(model, "is_active", True)),
        "is_default": bool(getattr(model, "is_default", False)),
        "use_count": use_count,
        "fail_count": fail_count,
        "last_used_label": last_used.strftime("%d.%m %H:%M") if last_used else "",
        "capabilities": sorted(_parse_capabilities(model)),
        **media_info,
    }


def select_models_for_scenario(
    models: list[dict[str, Any]],
    *,
    include_media: bool,
    selected_model_id: int | None = None,
) -> dict[str, Any]:
    """Filter, prioritize, and substitute the best eligible model for media vs text-only mode."""
    eligible: list[dict[str, Any]] = []
    for raw in models or []:
        mid = raw.get("id")
        is_wired = selected_model_id is not None and mid == selected_model_id
        if not raw.get("is_active", True) and not is_wired:
            continue
        if not is_wired and (
            is_classifier_like(raw.get("model_id", ""), raw.get("name", ""))
            or never_succeeded(raw.get("use_count"), raw.get("fail_count"))
        ):
            continue
        enriched = {**raw, **classify_model_media(raw)}
        eligible.append(enriched)

    if not eligible:
        return {
            "models": [],
            "recommended_model_id": None,
            "effective_model_id": None,
            "selected_model": None,
            "substituted": False,
            "limitation_note": "Нет доступных активных моделей. Подключите провайдера в разделе «Настройки».",
        }

    def _sort_key(item: dict[str, Any]) -> tuple:
        success_balance = int(item.get("use_count", 0) or 0) - int(item.get("fail_count", 0) or 0)
        source_rank = 1 if item.get("source") == "personal" else 0
        if include_media:
            return (
                int(item.get("media_tier", 0)),
                1 if item.get("is_default") else 0,
                success_balance,
                source_rank,
                -int(item.get("id", 0)),
            )
        return (
            1 if item.get("is_default") else 0,
            success_balance,
            source_rank,
            -int(item.get("id", 0)),
        )

    if include_media:
        media_models = [item for item in eligible if item.get("media_tier", 0) > 0]
        ordered = sorted(media_models if media_models else eligible, key=_sort_key, reverse=True)
    else:
        text_models = [item for item in eligible if item.get("supports_text", True)]
        ordered = sorted(text_models if text_models else eligible, key=_sort_key, reverse=True)

    recommended = ordered[0]
    effective = next((item for item in ordered if item["id"] == selected_model_id), None)
    substituted = False
    if effective is None:
        effective = recommended
        substituted = selected_model_id is not None and selected_model_id != recommended["id"]

    limitation_note: str | None = None
    if include_media:
        tier = int(effective.get("media_tier", 0))
        model_name = effective["name"]
        prefix = f"Подобрана лучшая доступная модель «{model_name}». " if substituted else ""
        if tier == 0:
            limitation_note = (
                f"{prefix}Нет моделей с поддержкой медиафайлов — "
                f"используется текстовая модель «{model_name}», изображения и видео анализироваться не будут."
            )
        elif tier == 2:
            limitation_note = (
                f"{prefix}Модель «{model_name}» анализирует текст и изображения, "
                "но не поддерживает видео — видеофайлы будут пропущены."
            )
        elif tier == 1:
            limitation_note = (
                f"{prefix}Модель «{model_name}» анализирует текст и видео, "
                "но не поддерживает изображения — изображения будут пропущены."
            )
        elif substituted:
            limitation_note = f"Выбранная модель не поддерживает медиа — заменена на «{model_name}»."

    return {
        "models": ordered,
        "recommended_model_id": recommended["id"],
        "effective_model_id": effective["id"],
        "selected_model": effective,
        "substituted": substituted,
        "limitation_note": limitation_note,
    }


def resolve_single_model_ids(
    selected_model: dict[str, Any] | None,
    *,
    include_media: bool,
) -> tuple[int | None, int | None, int | None]:
    """Map one user-selected model onto legacy (text, image, video) columns."""
    if not selected_model:
        return None, None, None
    model_id = int(selected_model["id"])
    image_id = model_id if (include_media and selected_model.get("supports_image")) else None
    video_id = model_id if (include_media and selected_model.get("supports_video")) else None
    return model_id, image_id, video_id


async def load_workspace_scenario_models(
    *,
    user_id: int | None,
    tenant_plan: str | None = None,
    wired_model_id: int | None = None,
) -> list[dict[str, Any]]:
    """Load personal models plus plan-included models eligible for this actor/workspace."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.core.database import async_session_maker
    from app.models.llm.llm_catalog import PERSONAL_CATALOG_KIND, PLATFORM_CATALOG_KIND, LLMCatalog
    from app.models.llm.llm_model import LLMModel
    from app.models.llm.llm_provider import LLMProvider
    from app.models.llm.plan_model_grant import PlanModelGrant

    plan_key = str(tenant_plan or "").strip().lower() or None
    entries: dict[int, dict[str, Any]] = {}

    async with async_session_maker() as session:
        # 1. Personal models owned by the current user.
        if isinstance(user_id, int) and user_id > 0:
            personal_stmt = (
                select(LLMModel)
                .join(LLMProvider, LLMProvider.id == LLMModel.provider_id)
                .join(LLMCatalog, LLMCatalog.id == LLMModel.catalog_id)
                .where(
                    LLMCatalog.kind == PERSONAL_CATALOG_KIND,
                    LLMCatalog.owner_user_id == user_id,
                    LLMCatalog.is_active.is_(True),
                    LLMModel.owner_user_id == user_id,
                    LLMModel.is_active.is_(True),
                    LLMProvider.owner_user_id == user_id,
                    LLMProvider.is_active.is_(True),
                )
                .options(selectinload(LLMModel.provider))
                .order_by(LLMModel.is_default.desc(), LLMModel.name, LLMModel.id)
            )
            for row in (await session.scalars(personal_stmt)).all():
                entries[row.id] = _model_dict(row, source="personal", source_label="Своя")

        # 2. Plan-granted platform models (when plan & grants exist).
        if plan_key in {"starter", "pro", "business"}:
            grant_stmt = (
                select(LLMModel, PlanModelGrant.is_default, PlanModelGrant.priority)
                .join(PlanModelGrant, PlanModelGrant.llm_model_id == LLMModel.id)
                .join(LLMProvider, LLMProvider.id == LLMModel.provider_id)
                .join(LLMCatalog, LLMCatalog.id == LLMModel.catalog_id)
                .where(
                    PlanModelGrant.plan == plan_key,
                    PlanModelGrant.is_active.is_(True),
                    LLMCatalog.kind == PLATFORM_CATALOG_KIND,
                    LLMCatalog.owner_user_id.is_(None),
                    LLMCatalog.is_active.is_(True),
                    LLMModel.owner_user_id.is_(None),
                    LLMModel.is_active.is_(True),
                    LLMProvider.owner_user_id.is_(None),
                    LLMProvider.is_active.is_(True),
                )
                .options(selectinload(LLMModel.provider))
                .order_by(PlanModelGrant.is_default.desc(), PlanModelGrant.priority, LLMModel.name, LLMModel.id)
            )
            for row, grant_default, _priority in (await session.execute(grant_stmt)).all():
                if row.id not in entries:
                    item = _model_dict(row, source="plan", source_label="По тарифу")
                    if grant_default:
                        item["is_default"] = True
                    entries[row.id] = item

        # 3. Compatibility fallback: if no plan grants are seeded yet in this DB,
        # list active platform catalog models (or all active non-foreign models).
        if not any(item["source"] == "plan" for item in entries.values()):
            platform_stmt = (
                select(LLMModel)
                .join(LLMProvider, LLMProvider.id == LLMModel.provider_id)
                .where(
                    LLMModel.owner_user_id.is_(None),
                    LLMModel.is_active.is_(True),
                    LLMProvider.owner_user_id.is_(None),
                    LLMProvider.is_active.is_(True),
                )
                .options(selectinload(LLMModel.provider))
                .order_by(LLMModel.is_default.desc(), LLMModel.name, LLMModel.id)
            )
            for row in (await session.scalars(platform_stmt)).all():
                if row.id not in entries:
                    entries[row.id] = _model_dict(row, source="plan", source_label="По тарифу")

        # 4. Keep an already-wired model visible if owned by the actor or platform.
        if isinstance(wired_model_id, int) and wired_model_id > 0 and wired_model_id not in entries:
            wired_stmt = (
                select(LLMModel)
                .join(LLMProvider, LLMProvider.id == LLMModel.provider_id)
                .where(LLMModel.id == wired_model_id)
                .options(selectinload(LLMModel.provider))
            )
            wired = (await session.scalars(wired_stmt)).first()
            if wired is not None and (wired.owner_user_id is None or wired.owner_user_id == user_id):
                src = "personal" if wired.owner_user_id == user_id else "plan"
                lbl = "Своя" if src == "personal" else "По тарифу"
                entries[wired.id] = _model_dict(wired, source=src, source_label=lbl)

    return list(entries.values())


async def is_model_eligible_for_user(
    session,
    *,
    model_id: int | None,
    user_id: int | None,
    tenant_plan: str | None = None,
) -> tuple[bool, str | None]:
    """Check whether a specific LLMModel is active and accessible to the payer user/plan."""
    if model_id is None:
        return True, None

    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.models.llm.llm_catalog import PERSONAL_CATALOG_KIND, PLATFORM_CATALOG_KIND, LLMCatalog
    from app.models.llm.llm_model import LLMModel
    from app.models.llm.plan_model_grant import PlanModelGrant

    model = await session.scalar(
        select(LLMModel)
        .where(LLMModel.id == int(model_id))
        .options(selectinload(LLMModel.provider))
        .execution_options(populate_existing=True)
    )
    provider = getattr(model, "provider", None) if model is not None else None
    if model is None or not bool(model.is_active) or provider is None or not bool(provider.is_active):
        return False, "model_unavailable"

    if model.owner_user_id is not None:
        if not isinstance(user_id, int) or user_id <= 0:
            return False, "model_not_accessible_to_payer"
        if model.owner_user_id != user_id or provider.owner_user_id != user_id:
            return False, "model_not_accessible_to_payer"
        catalog_id = getattr(model, "catalog_id", None)
        if catalog_id is not None:
            catalog = await session.scalar(select(LLMCatalog).where(LLMCatalog.id == catalog_id))
            if (
                catalog is None
                or not bool(catalog.is_active)
                or catalog.kind != PERSONAL_CATALOG_KIND
                or catalog.owner_user_id != user_id
            ):
                return False, "model_not_accessible_to_payer"
        return True, None

    if provider.owner_user_id is not None:
        return False, "model_unavailable"

    plan_key = str(tenant_plan or "").strip().lower() or None
    if plan_key in {"starter", "pro", "business"}:
        has_plan_grants = (
            await session.scalar(
                select(PlanModelGrant.id)
                .where(PlanModelGrant.plan == plan_key, PlanModelGrant.is_active.is_(True))
                .limit(1)
            )
            is not None
        )
        if has_plan_grants:
            granted = (
                await session.scalar(
                    select(PlanModelGrant.id)
                    .join(LLMModel, LLMModel.id == PlanModelGrant.llm_model_id)
                    .join(LLMCatalog, LLMCatalog.id == LLMModel.catalog_id)
                    .where(
                        PlanModelGrant.plan == plan_key,
                        PlanModelGrant.llm_model_id == model.id,
                        PlanModelGrant.is_active.is_(True),
                        LLMCatalog.kind == PLATFORM_CATALOG_KIND,
                        LLMCatalog.owner_user_id.is_(None),
                        LLMCatalog.is_active.is_(True),
                    )
                    .limit(1)
                )
                is not None
            )
            if not granted:
                return False, "model_not_in_plan"

    return True, None


async def check_scenario_models_eligible(
    session,
    *,
    model_ids: Iterable[int | None],
    user_id: int | None,
    tenant_plan: str | None = None,
) -> tuple[bool, str | None]:
    """Verify every distinct non-None model ID is eligible for the payer user/plan."""
    seen: set[int] = set()
    for raw_id in model_ids:
        if raw_id is None:
            continue
        mid = int(raw_id)
        if mid in seen:
            continue
        seen.add(mid)
        ok, reason = await is_model_eligible_for_user(
            session,
            model_id=mid,
            user_id=user_id,
            tenant_plan=tenant_plan,
        )
        if not ok:
            return False, reason
    return True, None
