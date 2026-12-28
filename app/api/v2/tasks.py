"""Versioned canonical task API (P22-T07).

The v1 `/tasks` namespace stays the social-monitoring surface; `/api/v2/tasks`
exposes the canonical local task so the web UI, the CLI and the agent tools act
on one identity. Every mutation delegates to the services accepted in P22-T03…
T06 — nothing here re-implements rights, versions or admission.
"""

import json
from typing import Annotated, Literal

from fastapi import Depends, Header, HTTPException, Path, Query

from app.api.deps import require_model_perm
from app.api.v1.conventions import business_router, validate_business_routes
from app.core.tenant_context import current_tenant_id
from app.schemas.work_tasks import (
    ClosureConfirmation,
    ClosureOutcome,
    ClosurePreview,
    DecisionConfirmation,
    DecisionOutcome,
    DecisionPreview,
    DecisionRequest,
    DeleteConfirmation,
    DeleteOutcome,
    DeletePreview,
    DeleteScope,
    EditorDraft,
    EditorDraftSaved,
    InstructionTemplateApply,
    InstructionTemplatePreview,
    InstructionTemplateSaved,
    InstructionTemplateSelection,
    LegacyTarget,
    PlanDraft,
    PlanHistory,
    PlanPreview,
    PlanPublication,
    PlanRestored,
    PlanRollback,
    PublishedPlan,
    ReopenChoice,
    ReopenConfirmation,
    RunReceipt,
    RunReceiptPage,
    RunWindowPage,
    ScenarioSync,
    ScheduleOutcome,
    ScheduleRequest,
    TaskPauseRequest,
    TaskPlanOut,
    TaskResultsDataOut,
    TaskResultsDeleteOutcome,
    TaskResultsDeleteRequest,
    TaskSourceList,
    WorkTaskActions,
    WorkTaskCompletion,
    WorkTaskCreate,
    WorkTaskPage,
    WorkTaskUpdate,
    WorkTaskVersion,
)
from app.services.commands.task_closure import task_closure_service
from app.services.commands.task_decisions import task_decision_service
from app.services.commands.task_deletion import task_deletion_service
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import CanonicalTaskOut, UpdateParticipation, task_service
from app.services.planner.legacy_identity import project_legacy_task
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.services.task_editor_drafts import save_draft
from app.services.task_execution_plans import execution_plan_service
from app.services.task_query_edit import QueryEdit, edit_queries
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
from app.services.task_run_triggers import task_trigger_service
from app.services.workspace.task_queries import task_page
from app.services.workspace.task_result_deletion import delete_task_results
from app.services.workspace.task_results_data import task_results_data
from app.services.workspace.task_run_window import run_window
from app.services.workspace.task_surface import canonical_task_actions
from app.types import ActionType

router = business_router("tasks", permission=require_model_perm("plannertask", ActionType.VIEW))

# Admission codes that are a state conflict rather than a malformed request.
CONFLICT_CODES = frozenset({"request_key_conflict", "occurrence_conflict", "active_run", "busy_run", "task_closed"})


async def invoke(operation):
    """Translate service refusals into the documented status codes, never details."""
    try:
        return await operation
    except PlannerUnavailable:
        raise HTTPException(404) from None
    except TaskRunAdmissionError as error:
        raise HTTPException(404 if "unavailable" in error.code else 422) from None
    except PlannerConflict:
        raise HTTPException(409) from None
    except PermissionError:
        raise HTTPException(403) from None
    except ExecutionPlanError as error:
        if str(error) == "workspace_task_limit":
            raise HTTPException(422, detail="workspace_task_limit") from None
        raise HTTPException(422) from None
    except ValueError:
        raise HTTPException(422) from None


async def _admission(operation):
    """Run-now: replay codes are conflicts, malformed keys invalid requests."""

    async def run():
        try:
            return await operation
        except TaskRunAdmissionError as error:
            if error.code in {"vk_refresh_pending", "source_busy"}:
                raise HTTPException(409, detail=error.code) from None
            raise HTTPException(409 if error.code in CONFLICT_CODES else 422) from None
        except PermissionError:
            raise HTTPException(403) from None
        except PlannerUnavailable:
            raise HTTPException(404) from None
        except PlannerConflict:
            raise HTTPException(409) from None
        except (ExecutionPlanError, ValueError):
            raise HTTPException(422) from None

    return await run()


@router.get("", response_model=WorkTaskPage)
async def list_tasks(
    limit: int = Query(50, ge=1, le=100),
    before_id: int | None = Query(None, gt=0),
    status: Literal["todo", "in_progress", "done", "cancelled"] | None = None,
    view: Literal["mine", "team"] | None = None,
    filters: (
        list[Literal["today", "scheduled", "overdue", "important", "commitments", "decisions", "closed"]] | None
    ) = Query(None),
):
    """Authorized page; active filters are applied in SQL before the cursor.

    «Все» is the absence of filters. Scope (`view`) is a separate axis and never
    changes which predicates apply.
    """
    if filters:
        return await invoke(
            task_page(
                scope=view,
                filters=tuple(filters),
                before_id=before_id,
                limit=limit,
                status=status,
            )
        )
    page = await invoke(task_service.list(limit=limit, before_id=before_id, status=status, view=view))
    return {**page, "items": [item.model_dump() if hasattr(item, "model_dump") else item for item in page["items"]]}


@router.get(
    "/eligible-sources",
    response_model=TaskSourceList,
    response_model_exclude_unset=True,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def list_eligible_sources(task_kind: str = Query(min_length=1, max_length=32)):
    """Read compatible source bindings. Never publish or execute a plan."""
    from app.services.task_source_eligibility import eligible_sources

    return await invoke(eligible_sources(task_kind))


@router.get("/run-window", response_model=RunWindowPage)
async def get_run_window(
    hours: int = Query(24, ge=1, le=168),
    limit: int = Query(50, ge=1, le=100),
    before_at: str | None = Query(None, max_length=64),
    before_id: int | None = Query(None, gt=0),
):
    """Rolling authorized run results; failed and partial runs stay visible."""
    try:
        return await invoke(run_window(hours=hours, limit=limit, before_at=before_at, before_id=before_id))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("/{task_id}", response_model=CanonicalTaskOut)
async def get_task(task_id: int = Path(gt=0)):
    return await invoke(task_service.get(task_id))


@router.post(
    "",
    response_model=CanonicalTaskOut,
    status_code=201,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.CREATE))],
)
async def create_task(request: WorkTaskCreate):
    return await invoke(task_service.create(request))


@router.patch(
    "/{task_id}",
    response_model=CanonicalTaskOut,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def update_task(request: WorkTaskUpdate, task_id: int = Path(gt=0)):
    return await invoke(task_service.update(task_id, request))


@router.post(
    "/{task_id}/editor-draft",
    response_model=EditorDraftSaved,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def save_editor_draft(request: EditorDraft, task_id: int = Path(gt=0)):
    """Store unfinished editor fields in the actor's task conversation."""
    await invoke(save_draft(task_id, request.expected_version, request.fields))
    return EditorDraftSaved(task_id=task_id, version=request.expected_version, saved=True)


@router.get("/{task_id}/plan/revisions", response_model=PlanHistory)
async def plan_revisions(task_id: int = Path(gt=0), limit: int = Query(20, ge=1, le=50)):
    """Read revision summaries and scenario drift without plan bodies."""
    revisions = await invoke(execution_plan_service.list_revisions(task_id, limit=limit))
    drift = await invoke(execution_plan_service.get_task_scenario_drift(task_id))
    return {"task_id": task_id, "revisions": revisions, "drift": drift}


@router.post(
    "/{task_id}/plan/sync-scenario",
    response_model=ScenarioSync,
    response_model_exclude_unset=True,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def sync_scenario(request: WorkTaskVersion, task_id: int = Path(gt=0)):
    return await invoke(execution_plan_service.sync_task_scenario(task_id, expected_version=request.expected_version))


@router.post(
    "/{task_id}/plan/instruction-template/preview",
    response_model=InstructionTemplatePreview,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def preview_instruction_template(request: InstructionTemplateSelection, task_id: int = Path(gt=0)):
    return await invoke(execution_plan_service.preview_instruction_template(task_id, scenario_id=request.scenario_id))


@router.post(
    "/{task_id}/plan/instruction-template",
    response_model=InstructionTemplateSaved,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def apply_instruction_template(request: InstructionTemplateApply, task_id: int = Path(gt=0)):
    return await invoke(
        execution_plan_service.apply_instruction_template(
            task_id,
            scenario_id=request.scenario_id,
            expected_version=request.expected_version,
            expected_template_signature=request.expected_template_signature,
        )
    )


@router.post(
    "/{task_id}/plan/rollback",
    response_model=PlanRestored,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def rollback_revision(request: PlanRollback, task_id: int = Path(gt=0)):
    """Append a revision restoring the selected plan without rewriting history."""
    return await invoke(
        execution_plan_service.rollback_revision(
            task_id, request.target_revision, expected_version=request.expected_version
        )
    )


@router.post(
    "/{task_id}/participants",
    response_model=CanonicalTaskOut,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def set_participant(request: UpdateParticipation, task_id: int = Path(gt=0)):
    return await invoke(task_service.set_participant(task_id, request))


@router.post(
    "/{task_id}/queries",
    response_model=PublishedPlan,
    response_model_exclude_none=True,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def update_queries(request: QueryEdit, task_id: int = Path(gt=0)):
    return await invoke(edit_queries(task_id, request))


@router.get("/{task_id}/plan", response_model=TaskPlanOut)
async def get_plan(task_id: int = Path(gt=0), revision: int | None = Query(None, gt=0)):
    return await invoke(execution_plan_service.get_plan(task_id, revision=revision))


@router.get("/{task_id}/results", response_model=TaskResultsDataOut)
async def get_task_results(
    task_id: int = Path(gt=0),
    run_id: int | None = Query(None, gt=0),
    limit: int = Query(20, ge=1, le=50),
    include_posts: bool = Query(True),
):
    return await invoke(task_results_data(task_id, run_id=run_id, limit=limit, include_posts=include_posts))


@router.post(
    "/{task_id}/plan/preview",
    response_model=PlanPreview,
    response_model_exclude_unset=True,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def preview_plan(request: PlanDraft, task_id: int = Path(gt=0)):
    return await invoke(execution_plan_service.preview(task_id, json.dumps(request.plan)))


@router.post(
    "/{task_id}/plan/publish",
    response_model=PublishedPlan,
    response_model_exclude_none=True,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def publish_plan(request: PlanPublication, task_id: int = Path(gt=0)):
    raw = json.dumps(request.plan)
    if request.launch_request_key is None:
        published = await invoke(
            execution_plan_service.publish(task_id, request.expected_version, raw, require_runnable=True)
        )
        return PublishedPlan(
            task_id=published.task_id,
            revision=published.revision,
            task_version=published.task_version,
        )
    publication = await _admission(
        task_run_service.publish_and_admit_manual(
            task_id,
            expected_version=request.expected_version,
            raw_json=raw,
            request_key=request.launch_request_key,
        )
    )
    run = publication.run
    return PublishedPlan(
        task_id=publication.task_id,
        revision=publication.revision,
        task_version=publication.task_version,
        run=RunReceipt(
            run_id=run.run_id,
            task_id=run.task_id,
            revision=run.revision,
            job_id=run.job_id,
            status=run.status,
            result=run.result,
            replayed=run.replayed,
        ),
    )


@router.post(
    "/{task_id}/pause",
    response_model=CanonicalTaskOut,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def pause_task(request: TaskPauseRequest, task_id: int = Path(gt=0)):
    return await invoke(
        task_service.pause(
            task_id,
            request.expected_version,
            request.comment,
            pause_schedule=request.pause_schedule,
        )
    )


@router.post(
    "/{task_id}/runs/{run_id}/cancel",
    response_model=RunReceipt,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def cancel_task_run(task_id: int = Path(gt=0), run_id: int = Path(gt=0)):
    return await invoke(task_run_service.cancel_run(task_id, run_id))


@router.post(
    "/{task_id}/results/delete",
    response_model=TaskResultsDeleteOutcome,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def delete_results(request: TaskResultsDeleteRequest, task_id: int = Path(gt=0)):
    return await invoke(delete_task_results(task_id, request.kind, item_id=request.item_id))


@router.get("/runs/{run_id}/results", response_model=dict)
async def run_results(run_id: int = Path(gt=0)):
    return await invoke(task_run_service.results(run_id))


@router.post(
    "/{task_id}/complete",
    response_model=WorkTaskCompletion,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def complete_task(request: WorkTaskVersion, task_id: int = Path(gt=0)):
    return await invoke(task_service.complete(task_id, request.expected_version))


@router.post(
    "/{task_id}/delete/preview",
    response_model=DeletePreview,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.DELETE))],
)
async def preview_delete(request: DeleteScope, task_id: int = Path(gt=0)):
    return await invoke(task_deletion_service.preview(task_id, scope=request.scope))


@router.post(
    "/{task_id}/delete",
    response_model=DeleteOutcome,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.DELETE))],
)
async def confirm_delete(request: DeleteConfirmation, task_id: int = Path(gt=0)):
    return await invoke(task_deletion_service.confirm(task_id, scope=request.scope, confirmation=request.confirmation))


@router.post(
    "/{task_id}/runs",
    response_model=RunReceipt,
    status_code=202,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def run_task(
    task_id: int = Path(gt=0),
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128),
    expected_revision: Annotated[int | None, Query(gt=0)] = None,
):
    async def admit():
        current = await _current_revision(task_id)
        # Admission checks replay before comparing the locked plan. Never
        # substitute a newer revision for one the caller already reviewed.
        try:
            return await task_run_service.admit_manual(
                task_id,
                expected_revision=current if expected_revision is None else expected_revision,
                request_key=idempotency_key,
            )
        except ExecutionPlanError as error:
            if expected_revision is not None and str(error) == "plan_revision_unavailable":
                raise HTTPException(409) from None
            raise

    return await _admission(admit())


async def _current_revision(task_id: int) -> int:
    """A run is admitted against the plan revision the caller can see right now."""
    reference = await execution_plan_service.get_reference(task_id)
    if reference is None:
        raise HTTPException(409)
    return reference.revision


@router.get("/{task_id}/runs", response_model=RunReceiptPage)
async def list_runs(
    task_id: int = Path(gt=0),
    limit: int = Query(50, ge=1, le=100),
    before_id: int | None = Query(None, gt=0),
):
    return await invoke(task_run_service.list_receipts(task_id, limit=limit, before_id=before_id))


@router.get("/{task_id}/actions", response_model=WorkTaskActions)
async def task_actions(task_id: int = Path(gt=0)):
    return await invoke(canonical_task_actions(task_id))


@router.post(
    "/{task_id}/close/preview",
    response_model=ClosurePreview,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def preview_close(task_id: int = Path(gt=0)):
    return await invoke(task_closure_service.preview(task_id, operation="close"))


@router.post(
    "/{task_id}/close",
    response_model=ClosureOutcome,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def close_task(request: ClosureConfirmation, task_id: int = Path(gt=0)):
    return await invoke(task_closure_service.confirm(task_id, operation="close", confirmation=request.confirmation))


@router.post(
    "/{task_id}/reopen/preview",
    response_model=ClosurePreview,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def preview_reopen(request: ReopenChoice, task_id: int = Path(gt=0)):
    return await invoke(
        task_closure_service.preview(task_id, operation="reopen", reactivate_schedule=request.reactivate_schedule)
    )


@router.post(
    "/{task_id}/reopen",
    response_model=ClosureOutcome,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def reopen_task(request: ReopenConfirmation, task_id: int = Path(gt=0)):
    return await invoke(
        task_closure_service.confirm(
            task_id,
            operation="reopen",
            reactivate_schedule=request.reactivate_schedule,
            confirmation=request.confirmation,
        )
    )


@router.post(
    "/{task_id}/schedule",
    response_model=ScheduleOutcome,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def set_schedule(request: ScheduleRequest, task_id: int = Path(gt=0)):
    return await invoke(
        task_trigger_service.configure(
            task_id,
            revision=request.revision,
            expected_version=request.expected_version,
            enabled=request.enabled,
        )
    )


@router.post(
    "/{task_id}/decisions/preview",
    response_model=DecisionPreview,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def preview_decision(request: DecisionRequest, task_id: int = Path(gt=0)):
    return await invoke(task_decision_service.preview(task_id, request.reference, outcome=request.outcome))


@router.post(
    "/{task_id}/decisions",
    response_model=DecisionOutcome,
    dependencies=[Depends(require_model_perm("plannertask", ActionType.UPDATE))],
)
async def decide(request: DecisionConfirmation, task_id: int = Path(gt=0)):
    return await invoke(task_decision_service.decide(task_id, confirmation=request.confirmation, reason=request.reason))


@router.get("/legacy/{namespace}/{legacy_id}", response_model=LegacyTarget)
async def resolve_legacy(namespace: str = Path(min_length=1, max_length=64), legacy_id: int = Path(gt=0)):
    """Opaque legacy URL → canonical task; unresolvable or invisible is one 404."""
    projected = await invoke(project_legacy_task(current_tenant_id(), namespace, legacy_id))
    return {"namespace": namespace, "legacy_id": legacy_id, "task": projected}


validate_business_routes(router)
