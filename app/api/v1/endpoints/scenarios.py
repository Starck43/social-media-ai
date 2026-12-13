"""
API endpoints for managing bot scenarios.

Bot scenarios define how AI should analyze content from sources,
including which analysis types to apply and what actions to take.
"""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.deps import require_model_perm
from app.models import AgentScenario, User
from app.schemas.scenario import (
    ScenarioCreate,
    ScenarioResponse,
    ScenarioUpdate,
)
from app.services.ai.scenario import PlanLimitError, scenario_service
from app.services.ai.scenario_schema import ScenarioSchemaError
from app.types import ActionType

router = APIRouter(tags=["scenarios"])


def _scenario_response(scenario: AgentScenario, warnings: list[str] | None = None) -> ScenarioResponse:
    from app.services.ai.scenario_builder import ScenarioBuilder

    media = set(ScenarioBuilder.media_types_for(list(scenario.content_types or [])))
    include_media = bool(media - {"text"}) if media else False
    return ScenarioResponse(
        id=scenario.id,
        name=scenario.name,
        description=scenario.description,
        task_type=getattr(scenario, "task_type", None) or "social",
        thinking_effort=getattr(scenario, "thinking_effort", None) or "medium",
        include_media=include_media,
        llm_model_id=scenario.text_llm_model_id or scenario.image_llm_model_id or scenario.video_llm_model_id,
        analysis_types=scenario.analysis_types or [],
        content_types=scenario.content_types or [],
        scope=scenario.scope,
        base_prompt=scenario.base_prompt,
        media_overrides=scenario.media_overrides,
        summary_prompt=scenario.summary_prompt,
        ai_prompt=scenario.ai_prompt,
        validation_warnings=warnings or [],
        is_active=scenario.is_active,
        max_tokens=scenario.max_tokens,
        output_schema=scenario.output_schema,
        created_at=scenario.created_at.isoformat() if scenario.created_at else "",
        updated_at=scenario.updated_at.isoformat() if scenario.updated_at else "",
    )


async def _require_crm_gate(task_type: str) -> None:
    """422 when `crm` is requested without a verified CRM connection of the acting user."""
    from app.integrations.catalog.crm_gate import creatable_for_current_actor, ensure_task_type_creatable

    try:
        ensure_task_type_creatable(task_type, await creatable_for_current_actor())
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.post("/scenarios", response_model=ScenarioResponse)
async def create_scenario(
    request: ScenarioCreate,
    _user: User = Depends(require_model_perm("agentscenario", ActionType.CREATE)),
):
    """Create a new agent scenario."""
    from app.services.ai.scenario_builder import ScenarioBuilder
    from app.types import ScenarioTaskType, ThinkingEffort

    task_type = ScenarioTaskType.normalize(request.task_type)
    await _require_crm_gate(task_type)
    thinking_effort = ThinkingEffort.normalize(request.thinking_effort)
    content_types = (
        ScenarioBuilder.content_types_for_media(request.include_media)
        if request.include_media is not None
        else request.content_types
    )
    analysis_types = request.analysis_types if task_type == "social" else []
    try:
        scenario = await scenario_service.create_scenario(
            name=request.name,
            description=request.description,
            task_type=task_type,
            thinking_effort=thinking_effort,
            analysis_types=analysis_types,
            content_types=content_types,
            scope=request.scope,
            base_prompt=request.base_prompt or request.ai_prompt,
            media_overrides=request.media_overrides,
            summary_prompt=request.summary_prompt,
            is_active=request.is_active,
            max_tokens=request.max_tokens,
            output_schema=request.output_schema,
            llm_strategy=ThinkingEffort(thinking_effort).to_llm_strategy(
                bool(set(ScenarioBuilder.media_types_for(content_types)) - {"text"})
            ),
            text_llm_model_id=request.llm_model_id,
        )
    except PlanLimitError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except ScenarioSchemaError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    return _scenario_response(scenario, getattr(request, "_validation_warnings", []))


@router.get("/scenarios", response_model=list[ScenarioResponse])
async def list_scenarios(
    is_active: Optional[bool] = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    _user: User = Depends(require_model_perm("agentscenario", ActionType.VIEW)),
):
    """List all bot scenarios with an optional filter by active status."""
    if is_active is True:
        scenarios = (
            await AgentScenario.objects.filter(is_active=True).order_by(AgentScenario.id).limit(limit).offset(offset)
        )
    elif is_active is False:
        scenarios = (
            await AgentScenario.objects.filter(is_active=False).order_by(AgentScenario.id).limit(limit).offset(offset)
        )
    else:
        scenarios = await AgentScenario.objects.filter().order_by(AgentScenario.id).limit(limit).offset(offset)

    return [_scenario_response(s) for s in scenarios]


@router.get("/scenarios/{scenario_id}", response_model=ScenarioResponse)
async def get_scenario(
    scenario_id: int,
    _user: User = Depends(require_model_perm("agentscenario", ActionType.VIEW)),
):
    """Get a specific bot scenario by ID."""
    scenario = await scenario_service.get_scenario_by_id(scenario_id)

    if not scenario:
        raise HTTPException(status_code=404, detail="Scenario not found")

    return _scenario_response(scenario)


@router.put("/scenarios/{scenario_id}", response_model=ScenarioResponse)
async def update_scenario(
    scenario_id: int,
    request: ScenarioUpdate,
    _user: User = Depends(require_model_perm("agentscenario", ActionType.UPDATE)),
):
    """Update a bot scenario — only provided fields are changed."""
    from app.services.ai.scenario_builder import ScenarioBuilder
    from app.types import ScenarioTaskType, ThinkingEffort

    updates = {}
    if request.name is not None:
        updates["name"] = request.name
    if request.description is not None:
        updates["description"] = request.description
    if request.task_type is not None:
        updates["task_type"] = ScenarioTaskType.normalize(request.task_type)
        if updates["task_type"] == ScenarioTaskType.CRM.value:
            current = await scenario_service.get_scenario_by_id(scenario_id)
            if current is not None and ScenarioTaskType.normalize(current.task_type) != ScenarioTaskType.CRM.value:
                await _require_crm_gate(updates["task_type"])
    if request.thinking_effort is not None:
        updates["thinking_effort"] = ThinkingEffort.normalize(request.thinking_effort)
    if request.analysis_types is not None:
        updates["analysis_types"] = request.analysis_types
    if request.include_media is not None:
        updates["content_types"] = ScenarioBuilder.content_types_for_media(request.include_media)
    elif request.content_types is not None:
        updates["content_types"] = request.content_types
    if request.llm_model_id is not None:
        updates["text_llm_model_id"] = request.llm_model_id
    if request.scope is not None:
        updates["scope"] = request.scope
    if request.base_prompt is not None or request.ai_prompt is not None:
        updates["base_prompt"] = request.base_prompt if request.base_prompt is not None else request.ai_prompt
    if request.media_overrides is not None:
        updates["media_overrides"] = request.media_overrides
    if request.summary_prompt is not None:
        updates["summary_prompt"] = request.summary_prompt
    if request.is_active is not None:
        updates["is_active"] = request.is_active
    if request.max_tokens is not None:
        updates["max_tokens"] = request.max_tokens
    if "output_schema" in request.model_fields_set:
        # Explicit null clears the custom schema; omission leaves it unchanged.
        updates["output_schema"] = request.output_schema

    try:
        scenario = await scenario_service.update_scenario(scenario_id, **updates)
    except ScenarioSchemaError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    if not scenario:
        raise HTTPException(status_code=404, detail="Scenario not found")

    return _scenario_response(scenario, getattr(request, "_validation_warnings", []))


@router.delete("/scenarios/{scenario_id}")
async def delete_scenario(
    scenario_id: int,
    _user: User = Depends(require_model_perm("agentscenario", ActionType.DELETE)),
):
    """Delete a bot scenario."""
    deleted = await scenario_service.delete_scenario(scenario_id)

    if not deleted:
        raise HTTPException(status_code=404, detail="Scenario not found")

    return {"status": "deleted", "scenario_id": scenario_id}
