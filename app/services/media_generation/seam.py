"""Safe Draft UI view-model builder, Agent Tool seam, and Typed Task step seam (P22-T95).

Shared wiring (`app/services/task_run_worker.py`, `app/agent/toolset/`, `app/services/task_results.py`)
is owned by open PR #644 (P22-T88). These narrow hooks follow the exact repo error/result
conventions (`{"error", "code"}` and typed task receipts) so post-PR-#644 integration is a
single-line delegation without touching PR #644 files now.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Iterable, Mapping

from pydantic import ValidationError

from app.services.media_generation.artifacts import ImageDraftArtifactStore
from app.services.media_generation.contracts import (
    ALLOWED_ASPECT_RATIOS,
    ASPECT_RATIO_DIMENSIONS,
    OPERATION_CATEGORY,
    OPERATION_NAME,
    ImageDraftError,
    ImageDraftRequest,
    ImageDraftResult,
    RunAttribution,
)
from app.services.media_generation.service import ImageDraftAdmissionPolicy, ImageDraftGenerationService

_RU_ERROR_LABELS: dict[str, str] = {
    "media_generation_disabled": "Генерация изображений отключена в этом рабочем пространстве.",
    "live_provider_not_activated": "Живой провайдер изображений не активирован и требует отдельного согласования.",
    "provider_missing": "Нет доступной модели с поддержкой генерации изображений.",
    "provider_unavailable": "Провайдер генерации изображений временно недоступен.",
    "model_capability_unfit": "Выбранная модель не поддерживает операцию генерации изображений.",
    "quota_denied": "Дневная квота на генерацию черновиков изображений исчерпана.",
    "daily_cost_limit_exceeded": "Превышен дневной лимит расходов рабочего пространства.",
    "plan_grant_missing": "Текущий тариф не разрешает использование выбранной модели генерации.",
    "catalog_access_missing": "Модель недоступна в каталоге текущего рабочего пространства.",
    "permission_denied": "Недостаточно прав для запуска генерации черновика изображения.",
    "actor_unresolved": "Не удалось подтвердить пользователя для запуска операции.",
    "tenant_unresolved": "Не выбрано активное рабочее пространство.",
    "attachment_unauthorized": "Выбранное вложение недоступно или принадлежит другому пространству/пользователю.",
    "attachment_boundary_denied": "Локальное вложение не может быть передано в генерацию без локальной политики.",
    "scenario_access_denied": "Выбранный сценарий недоступен в текущем пространстве.",
    "auto_publish_forbidden": "Автоматическая публикация запрещена: требуется отдельное подтверждение.",
    "workspace_upload_approval_required": (
        "Загрузка в файлы пространства требует включённого гейта и отдельного одобрения."
    ),
    "publication_approval_required": "Публикация черновика требует отдельного одобрения.",
    "schedule_alias_attribution_forbidden": "Нельзя использовать алиас расписания для атрибуции расходов.",
    "payer_consent_pin_required": "Для задачи необходимо закрепить плательщика и версию согласия.",
    "task_run_pin_required": "Для задачи необходимо закрепить task_id, task_run_id и revision.",
    "invalid_request": "Проверьте параметры запроса: текст промпта, формат и список вложений.",
}


def redact_error_for_ui(code: str) -> str:
    return _RU_ERROR_LABELS.get(code, "Операция генерации отклонена политикой безопасности.")


async def image_draft_tool_execute(
    payload: Mapping[str, Any],
    *,
    service: ImageDraftGenerationService,
    policy: ImageDraftAdmissionPolicy,
    session: Any = None,
    artifact_store: ImageDraftArtifactStore | None = None,
) -> dict[str, Any]:
    """Agent-tool seam returning bounded `{"ok": True, ...}` or `{"error", "code"}`."""
    raw = dict(payload or {})
    attribution_raw = dict(raw.get("attribution") or {})
    attribution_raw.setdefault("source_surface", "agent_tool")
    raw["attribution"] = attribution_raw
    try:
        req = ImageDraftRequest.model_validate(raw)
        result = await service.generate(req, policy=policy, session=session, artifact_store=artifact_store)
    except ImageDraftError as exc:
        return {"error": redact_error_for_ui(exc.code), "code": exc.code}
    except ValidationError:
        return {"error": redact_error_for_ui("invalid_request"), "code": "invalid_request"}
    return {
        "ok": True,
        "operation": OPERATION_NAME,
        "operation_category": OPERATION_CATEGORY,
        "artifact": result.artifact.to_safe_dict(),
        "progress": {
            "status": result.progress.status,
            "events": [asdict(ev) for ev in result.progress.events],
            "failure_code": result.progress.failure_code,
        },
        "brief": {
            "scenario_id": result.brief.scenario_id,
            "scenario_name": result.brief.scenario_name,
            "input_count": len(result.brief.input_refs),
            "brief_sha256": result.brief.brief_sha256,
        },
        "provider_mode": result.provider_mode,
        "charged_usd": str(result.charged_usd),
    }


async def run_typed_image_draft_task_step(
    step_payload: Mapping[str, Any],
    *,
    task_id: int,
    task_run_id: int,
    task_revision: int,
    payer_user_id: int | None,
    consent_version: int | None,
    payer_source: str = "explicit_task_payer",
    service: ImageDraftGenerationService,
    policy: ImageDraftAdmissionPolicy,
    session: Any = None,
    artifact_store: ImageDraftArtifactStore | None = None,
) -> ImageDraftResult:
    """Typed task execution hook for `media.generate_image_draft` with mandatory T85 pin."""
    raw = dict(step_payload or {})
    raw["attribution"] = RunAttribution(
        source_surface="task",
        task_id=task_id,
        task_run_id=task_run_id,
        task_revision=task_revision,
        payer_user_id=payer_user_id,
        consent_version=consent_version,
        payer_source=payer_source,
    )
    req = ImageDraftRequest.model_validate(raw)
    return await service.generate(req, policy=policy, session=session, artifact_store=artifact_store)


def build_image_draft_panel_context(
    *,
    state: str = "ready",
    prompt: str = "",
    aspect_ratio: str = "1:1",
    action_url: str = "",
    csrf_token: str = "",
    selected_inputs: Iterable[Mapping[str, Any]] = (),
    scenario: Mapping[str, Any] | None = None,
    result: ImageDraftResult | None = None,
    preview_url: str | None = None,
    error_code: str | None = None,
    can_generate: bool = True,
    unavailable_reason: str | None = None,
    can_upload_workspace: bool = False,
    can_publish: bool = False,
) -> dict[str, Any]:
    """Build a safe, redacted template context for `web/_image_draft_panel.html`."""
    effective_state = state
    if result is not None:
        effective_state = result.progress.status
    elif error_code:
        effective_state = "denied" if error_code.endswith("denied") or "forbidden" in error_code else "failed"
    elif not can_generate:
        effective_state = "unavailable"

    aspect_options = [
        (ratio, f"Пропорция {ratio}", f"{ASPECT_RATIO_DIMENSIONS[ratio][0]}×{ASPECT_RATIO_DIMENSIONS[ratio][1]}")
        for ratio in ALLOWED_ASPECT_RATIOS
    ]

    artifact_view = None
    if result is not None:
        art = result.artifact
        artifact_view = {
            "artifact_id": art.artifact_id,
            "width": art.width,
            "height": art.height,
            "size_bytes": art.size_bytes,
            "mime_type": art.mime_type,
            "sha256_short": art.sha256[:12],
            "provider_mode": art.provider_mode,
            "model_identifier": art.model_identifier,
            "charged_usd": str(art.charged_usd),
            "status": art.status,
            "published": art.published,
            "uploaded_to_workspace": art.uploaded_to_workspace,
            "preview_url": preview_url,
            "selected_input_refs": list(art.selected_input_refs),
        }

    safe_inputs = [
        {
            "kind": str(item.get("kind", "")),
            "ref_id": str(item.get("ref_id", "")),
            "title": str(item.get("title", ""))[:120],
            "boundary": str(item.get("boundary", "cloud")),
        }
        for item in selected_inputs
    ]

    safe_scenario = None
    if scenario:
        safe_scenario = {
            "id": scenario.get("id"),
            "name": str(scenario.get("name", ""))[:120],
        }

    return {
        "operation": OPERATION_NAME,
        "operation_category": OPERATION_CATEGORY,
        "state": effective_state,
        "prompt": prompt,
        "aspect_ratio": aspect_ratio if aspect_ratio in ALLOWED_ASPECT_RATIOS else "1:1",
        "aspect_options": aspect_options,
        "action_url": action_url,
        "csrf_token": csrf_token,
        "selected_inputs": safe_inputs,
        "scenario": safe_scenario,
        "artifact": artifact_view,
        "error_code": error_code,
        "error_message": redact_error_for_ui(error_code) if error_code else None,
        "can_generate": bool(can_generate),
        "unavailable_reason": unavailable_reason,
        "can_upload_workspace": bool(can_upload_workspace),
        "can_publish": bool(can_publish),
    }
