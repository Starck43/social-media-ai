"""Canonical work-task tools (P22-T07) over the same services as `/api/v2/tasks`.

The agent surface never re-implements rights, versions or admission: every
handler calls the module the API calls, and a refusal becomes the same bounded
`{"error", "code"}` shape the rest of the toolset uses.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import CreateTask, UpdateParticipation, UpdateTask, task_service
from app.services.planner.contracts import TaskReschedule
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.services.task_run_admission import TaskRunAdmissionError

ERRORS = {
    "not_found": ("Work task unavailable", "work_task_unavailable"),
    "denied": ("Permission denied", "work_task_denied"),
    "stale": ("The task changed; reload it", "work_task_stale"),
    "invalid": ("Invalid work task request", "work_task_invalid_request"),
}


def _failure(kind: str) -> dict[str, Any]:
    message, code = ERRORS[kind]
    return {"error": message, "code": code}


async def _call(operation, *, conflict: str = "stale") -> Any:
    try:
        return await operation
    except PlannerUnavailable:
        return _failure("not_found")
    except PlannerConflict:
        return _failure(conflict)
    except (ExecutionPlanError, TaskRunAdmissionError) as error:
        if isinstance(error, TaskRunAdmissionError):
            if error.code == "vk_refresh_pending":
                return {"error": "The run has not started. Try again in a few seconds.", "code": error.code}
            if error.code == "source_busy":
                return {"error": "Try again when source collection or analysis finishes.", "code": error.code}
        if str(error) == "workspace_task_limit":
            return {"error": "Pause another schedule or change the workspace plan", "code": "workspace_task_limit"}
        return _failure("invalid")
    except PermissionError:
        return _failure("denied")
    except ValueError:
        return _failure("invalid")


def _failed(result) -> bool:
    return isinstance(result, dict) and "error" in result


def _dump(model) -> dict[str, Any]:
    if hasattr(model, "model_dump"):
        return model.model_dump(mode="json")
    if hasattr(model, "__dataclass_fields__"):
        return dataclasses.asdict(model)
    return model


def _outcome(result) -> dict[str, Any]:
    return result if _failed(result) else _dump(result)


async def work_task_sources(task_kind: str) -> dict:
    from app.services.task_source_eligibility import eligible_sources

    return await _call(eligible_sources(task_kind))


async def work_task_list(limit: int = 50, before_id: int | None = None, view: str | None = None) -> dict:
    result = await _call(task_service.list(limit=limit, before_id=before_id, view=view))
    if _failed(result):
        return result
    return {**result, "items": [_dump(item) for item in result["items"]]}


async def work_task_get(task_id: int) -> dict:
    result = await _call(task_service.get(task_id))
    if _failed(result):
        return result
    from app.services.task_editor_drafts import read_draft

    return {**_dump(result), "editor_draft": await read_draft(task_id)}


async def work_task_editor_draft(task_id: int, expected_version: int, fields: dict[str, Any]) -> dict:
    from app.services.task_editor_drafts import save_draft

    result = await _call(save_draft(task_id, expected_version, fields))
    if _failed(result):
        return result
    # The draft lives in the actor's task transcript; the Task itself is unchanged.
    return {"task_id": task_id, "version": expected_version, "saved": True}


async def work_task_create(task: dict[str, Any]) -> dict:
    try:
        request = CreateTask.model_validate(task)
    except ValueError:
        return _failure("invalid")
    result = await _call(task_service.create(request))
    return result if _failed(result) else _dump(result)


async def work_task_edit(task_id: int, changes: dict[str, Any]) -> dict:
    if not isinstance(changes, dict):
        return _failure("invalid")
    schedule_keys = {"due_date", "due_at", "timezone", "recurrence"}
    has_schedule = any(key in changes for key in schedule_keys)
    update_changes = {k: v for k, v in changes.items() if k not in schedule_keys}
    has_update = any(key not in {"expected_version", "scope"} for key in update_changes)

    if not has_schedule:
        try:
            request = UpdateTask.model_validate(changes)
        except ValueError:
            return _failure("invalid")
        result = await _call(task_service.update(task_id, request))
        return result if _failed(result) else _dump(result)

    current = None
    if has_update:
        try:
            request = UpdateTask.model_validate(update_changes)
        except ValueError:
            return _failure("invalid")
        current = await _call(task_service.update(task_id, request))
        if _failed(current):
            return current
    else:
        current = await _call(task_service.get(task_id))
        if _failed(current):
            return current

    expected_version = current.version if has_update else changes.get("expected_version")
    reschedule_payload: dict[str, Any] = {
        "expected_version": expected_version,
        "scope": changes.get("scope"),
        "timezone": (
            changes["timezone"] if "timezone" in changes and changes["timezone"] is not None else current.timezone
        ),
        "recurrence": changes["recurrence"] if "recurrence" in changes else current.recurrence,
    }
    if "due_at" in changes or "due_date" in changes:
        reschedule_payload["due_at"] = changes.get("due_at")
        reschedule_payload["due_date"] = changes.get("due_date")
    else:
        reschedule_payload["due_at"] = current.due_at
        reschedule_payload["due_date"] = current.due_date

    try:
        reschedule_req = TaskReschedule.model_validate(reschedule_payload)
    except ValueError:
        return _failure("invalid")
    result = await _call(task_service.reschedule(task_id, reschedule_req))
    return result if _failed(result) else _dump(result)


async def work_task_set_participant(
    task_id: int,
    expected_version: int,
    user_id: int,
    role: str,
    enabled: bool,
    can_run: bool = False,
    can_edit_queries: bool = False,
) -> dict:
    try:
        request = UpdateParticipation(
            expected_version=expected_version,
            user_id=user_id,
            role=role,
            enabled=enabled,
            can_run=can_run,
            can_edit_queries=can_edit_queries,
        )
    except ValueError:
        return _failure("invalid")
    return _outcome(await _call(task_service.set_participant(task_id, request)))


async def work_task_update_queries(task_id: int, expected_version: int, step: str, queries: list[str]) -> dict:
    from app.services.task_query_edit import QueryEdit, edit_queries

    try:
        request = QueryEdit(expected_version=expected_version, step=step, queries=queries)
    except ValueError:
        return _failure("invalid")
    return _outcome(await _call(edit_queries(task_id, request)))


def participant_review(args: dict) -> str:
    role = "соисполнитель" if args["role"] == "collaborator" else "наблюдатель"
    target = f'в задаче №{args["task_id"]} (версия {args["expected_version"]}) для пользователя №{args["user_id"]}'
    if not args["enabled"]:
        return f"снять роль «{role}» {target}. Права этой роли на запуск и изменение запросов будут сняты"
    run = "да" if args.get("can_run") else "нет"
    edit = "да" if args.get("can_edit_queries") else "нет"
    return f"установить роль «{role}» {target}. Запрашиваемые права на запуск — {run}, изменение запросов — {edit}"


def query_review(args: dict) -> str:
    step = json.dumps(args["step"], ensure_ascii=False)
    queries = ", ".join(json.dumps(value, ensure_ascii=False) for value in args["queries"])
    return (
        f'заменить запросы шага {step} задачи №{args["task_id"]} (версия {args["expected_version"]}) на {queries}. '
        "Сохранение создаст новую версию плана без запуска, поставит существующее расписание на паузу "
        "и сбросит точку продолжения поиска"
    )


async def work_task_plan_get(task_id: int, revision: int | None = None) -> dict:
    from app.services.task_execution_plans import execution_plan_service

    return await _call(execution_plan_service.get_plan(task_id, revision=revision))


async def work_task_revisions(task_id: int, limit: int = 20) -> dict:
    from app.services.task_execution_plans import execution_plan_service

    revisions = await _call(execution_plan_service.list_revisions(task_id, limit=limit))
    if _failed(revisions):
        return revisions
    drift = await _call(execution_plan_service.get_task_scenario_drift(task_id))
    return {
        "task_id": task_id,
        "revisions": revisions,
        "drift": None if _failed(drift) else drift,
    }


async def work_task_sync_scenario(task_id: int, expected_version: int | None = None) -> dict:
    from app.services.task_execution_plans import execution_plan_service

    return await _call(
        execution_plan_service.sync_task_scenario(
            task_id,
            expected_version=expected_version,
            source="agent",
        )
    )


async def work_task_instruction_template_preview(task_id: int, scenario_id: int | None) -> dict:
    from app.services.task_execution_plans import execution_plan_service

    return await _call(execution_plan_service.preview_instruction_template(task_id, scenario_id=scenario_id))


async def work_task_instruction_template_apply(
    task_id: int,
    scenario_id: int | None,
    expected_version: int,
    expected_template_signature: str | None,
) -> dict:
    from app.services.task_execution_plans import execution_plan_service

    return await _call(
        execution_plan_service.apply_instruction_template(
            task_id,
            scenario_id=scenario_id,
            expected_version=expected_version,
            expected_template_signature=expected_template_signature,
        )
    )


async def work_task_rollback_revision(task_id: int, target_revision: int, expected_version: int | None = None) -> dict:
    from app.services.task_execution_plans import execution_plan_service

    return await _call(
        execution_plan_service.rollback_revision(
            task_id,
            target_revision,
            expected_version=expected_version,
            source="agent",
        )
    )


async def work_task_read_results(
    task_id: int, run_id: int | None = None, limit: int = 20, include_posts: bool = True
) -> dict:
    from app.services.workspace.task_results_data import task_results_data

    return await _call(task_results_data(task_id, run_id=run_id, limit=limit, include_posts=include_posts))


async def work_task_pause(task_id: int, expected_version: int, comment: str, pause_schedule: bool = True) -> dict:
    result = await _call(task_service.pause(task_id, expected_version, comment, pause_schedule=pause_schedule))
    return result if _failed(result) else _dump(result)


async def work_task_delete_results(task_id: int, kind: str, item_id: int | None = None) -> dict:
    from app.services.workspace.task_result_deletion import delete_task_results

    return await _call(delete_task_results(task_id, kind, item_id=item_id), conflict="invalid")


async def work_task_preview(task_id: int, plan: dict[str, Any]) -> dict:
    from app.services.task_execution_plans import execution_plan_service

    return await _call(execution_plan_service.preview(task_id, json.dumps(plan)))


async def work_task_results(run_id: int) -> dict:
    from app.services.task_run_admission import task_run_service

    return await _call(task_run_service.results(run_id))


async def work_task_run_window(
    hours: int = 24, limit: int = 50, before_at: str | None = None, before_id: int | None = None
) -> dict:
    from app.services.workspace.task_run_window import run_window

    return await _call(run_window(hours=hours, limit=limit, before_at=before_at, before_id=before_id))


async def work_task_publish(
    task_id: int, expected_version: int, plan: dict[str, Any], launch_request_key: str | None = None
) -> dict:
    from app.services.task_execution_plans import execution_plan_service

    raw_json = json.dumps(plan)
    if launch_request_key is None:
        result = await _call(execution_plan_service.publish(task_id, expected_version, raw_json, require_runnable=True))
        return _outcome(result)
    from app.services.task_run_admission import task_run_service

    result = await _call(
        task_run_service.publish_and_admit_manual(
            task_id,
            expected_version=expected_version,
            raw_json=raw_json,
            request_key=launch_request_key,
        )
    )
    return _outcome(result)


async def work_task_complete(task_id: int, expected_version: int) -> dict:
    result = await _call(task_service.complete(task_id, expected_version))
    if _failed(result):
        return result
    return result.model_dump(mode="json")


async def work_task_close_preview(task_id: int) -> dict:
    from app.services.commands.task_closure import task_closure_service

    return _outcome(await _call(task_closure_service.preview(task_id, operation="close")))


async def work_task_close(task_id: int, confirmation: str) -> dict:
    from app.services.commands.task_closure import task_closure_service

    return _outcome(await _call(task_closure_service.confirm(task_id, operation="close", confirmation=confirmation)))


async def work_task_reopen_preview(task_id: int, reactivate_schedule: bool = False) -> dict:
    from app.services.commands.task_closure import task_closure_service

    return _outcome(
        await _call(task_closure_service.preview(task_id, operation="reopen", reactivate_schedule=reactivate_schedule))
    )


async def work_task_reopen(task_id: int, confirmation: str, reactivate_schedule: bool = False) -> dict:
    from app.services.commands.task_closure import task_closure_service

    return _outcome(
        await _call(
            task_closure_service.confirm(
                task_id, operation="reopen", reactivate_schedule=reactivate_schedule, confirmation=confirmation
            )
        )
    )


async def work_task_schedule(task_id: int, enabled: bool, revision: int, expected_version: int) -> dict:
    """Pause or arm the published schedule independently of any manual run."""
    from app.services.task_run_triggers import task_trigger_service

    return _outcome(
        await _call(
            task_trigger_service.configure(
                task_id, revision=revision, expected_version=expected_version, enabled=enabled
            )
        )
    )


async def work_task_delete_preview(task_id: int, scope: str) -> dict:
    from app.services.commands.task_deletion import task_deletion_service

    result = await _call(task_deletion_service.preview(task_id, scope=scope))
    return result if _failed(result) else {**_dump(result), "expires_in": result.expires_in}


async def work_task_delete(task_id: int, scope: str, confirmation: str) -> dict:
    from app.services.commands.task_deletion import task_deletion_service

    result = await _call(task_deletion_service.confirm(task_id, scope=scope, confirmation=confirmation))
    return result if _failed(result) else _dump(result)


def _receipt_dict(result) -> dict[str, Any]:
    return {
        "run_id": result.run_id,
        "task_id": result.task_id,
        "revision": result.revision,
        "job_id": result.job_id,
        "status": result.status,
        "result": result.result,
        "replayed": result.replayed,
    }


async def work_task_run(task_id: int, request_key: str, expected_revision: int | None = None) -> dict:
    from app.services.task_execution_plans import execution_plan_service
    from app.services.task_run_admission import task_run_service

    async def admit():
        reference = await execution_plan_service.get_reference(task_id)
        if reference is None:
            raise PlannerConflict("stale_version")
        revision = reference.revision if expected_revision is None else expected_revision
        return await task_run_service.admit_manual(task_id, expected_revision=revision, request_key=request_key)

    result = await _call(admit())
    if _failed(result):
        return result
    return _receipt_dict(result)


async def work_task_cancel_run(task_id: int, run_id: int) -> dict:
    from app.services.task_run_admission import task_run_service

    result = await _call(task_run_service.cancel_run(task_id, run_id), conflict="invalid")
    if _failed(result):
        return result
    return _receipt_dict(result)


async def work_task_runs(task_id: int, limit: int = 50, before_id: int | None = None) -> dict:
    from app.services.task_run_admission import task_run_service

    page = await _call(task_run_service.list_receipts(task_id, limit=limit, before_id=before_id))
    if _failed(page):
        return page
    return {**page, "items": [_dump(item) for item in page["items"]]}


async def work_task_actions(task_id: int) -> dict:
    from app.services.workspace.task_surface import canonical_task_actions

    return await _call(canonical_task_actions(task_id))


async def work_task_decision_preview(task_id: int, reference: str, outcome: str) -> dict:
    from app.services.commands.task_decisions import task_decision_service

    return await _call(task_decision_service.preview(task_id, reference, outcome=outcome))


async def work_task_decide(task_id: int, confirmation: str, reason: str = "") -> dict:
    from app.services.commands.task_decisions import task_decision_service

    return await _call(task_decision_service.decide(task_id, confirmation=confirmation, reason=reason))


async def work_task_resolve_legacy(namespace: str, legacy_id: int) -> dict:
    from app.core.tenant_context import current_tenant_id
    from app.services.planner.legacy_identity import project_legacy_task

    projected = await _call(project_legacy_task(current_tenant_id(), namespace, legacy_id))
    if _failed(projected):
        return projected
    return {"namespace": namespace, "legacy_id": legacy_id, "task": projected.model_dump(mode="json")}


READ = "planner.task.view"
WRITE = "planner.task.update"


_ADVICE_MAX_STEPS = 12
_ADVICE_MAX_TEXT = 500
_ADVICE_STEP_KEY_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")


def _advice_invalid(code: str, reason: str) -> dict[str, Any]:
    return {
        "valid": False,
        "advisory_only": True,
        "persisted": False,
        "code": code,
        "reason": reason,
    }


def _bounded_text(value: Any, limit: int = _ADVICE_MAX_TEXT) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.replace("\x00", " ").split())
    return cleaned[:limit]


def _bounded_list(values: Any, *, max_items: int, item_limit: int = 240) -> list[str]:
    if not isinstance(values, list):
        return []
    items: list[str] = []
    for raw in values[:max_items]:
        text = _bounded_text(raw, item_limit)
        if text:
            items.append(text)
    return items


def _bounded_draft_preview(draft: Any) -> dict[str, Any]:
    """Keep task draft fields strictly bounded and typed as inert data."""
    if not isinstance(draft, dict):
        return {}
    preview: dict[str, Any] = {}
    for key, value in list(draft.items())[:12]:
        if not isinstance(key, str) or key.startswith("_"):
            continue
        if isinstance(value, (bool, int, float)):
            preview[key] = value
        elif isinstance(value, str):
            preview[key] = _bounded_text(value, 240)
        elif isinstance(value, list):
            preview[key] = _bounded_list(value, max_items=10, item_limit=120)
    return preview


def _proposal_graph(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """Both advice and linked drafts refer only to unique local keys in a DAG."""
    normalized_steps: list[dict[str, Any]] = []
    key_to_id: dict[str, str] = {}
    raw_deps: dict[str, list[str]] = {}
    for idx, raw_step in enumerate(steps, start=1):
        if not isinstance(raw_step, dict):
            return _advice_invalid("advice_invalid_step", "Each step must be an object.")
        key = raw_step.get("key")
        if (
            not isinstance(key, str)
            or not (1 <= len(key) <= 32)
            or not key[0].isalpha()
            or any(ch not in _ADVICE_STEP_KEY_CHARS for ch in key)
        ):
            return _advice_invalid("advice_invalid_step", "Step key must be lowercase alphanumeric/underscore/hyphen.")
        if key in key_to_id:
            return _advice_invalid("advice_duplicate_step", f"Duplicate step key: {key}")
        title = _bounded_text(raw_step.get("title"), 200)
        output = _bounded_text(raw_step.get("output"), 300)
        if not title or not output:
            return _advice_invalid("advice_invalid_step", f"Step {key} requires non-empty title and output.")
        deps_raw = raw_step.get("depends_on") or []
        if not isinstance(deps_raw, list) or any(not isinstance(d, str) for d in deps_raw):
            return _advice_invalid("advice_invalid_step", f"Step {key} depends_on must be a list of step keys.")
        proposal_id = f"proposal-step-{idx}"
        key_to_id[key] = proposal_id
        raw_deps[key] = list(dict.fromkeys(deps_raw))
        reusable_ref = _bounded_text(raw_step.get("reusable_ref"), 120) if raw_step.get("reusable_ref") else None
        normalized_steps.append(
            {
                "proposal_step_id": proposal_id,
                "key": key,
                "title": title,
                "goal": _bounded_text(raw_step.get("goal"), 400) or title,
                "inputs": _bounded_list(raw_step.get("inputs"), max_items=20, item_limit=200),
                "output": output,
                "depends_on": [],
                "human_decision": bool(raw_step.get("human_decision", False)),
                "independent_retries": bool(raw_step.get("independent_retries", False)),
                "blockers": _bounded_list(raw_step.get("blockers"), max_items=10, item_limit=240),
                "reusable_ref": reusable_ref,
                "reuse_task_id": raw_step.get("reuse_task_id"),
                "result_kind": raw_step.get("result_kind", "success"),
            }
        )

    # Validate prerequisite references (reject self-dependencies and unknown keys).
    indegree: dict[str, int] = {key: 0 for key in key_to_id}
    children: dict[str, list[str]] = {key: [] for key in key_to_id}
    for step in normalized_steps:
        key = step["key"]
        resolved_deps: list[str] = []
        for dep_key in raw_deps[key]:
            if dep_key == key or dep_key not in key_to_id:
                return _advice_invalid(
                    "advice_missing_prerequisite",
                    f"Step {key} references unknown or self prerequisite: {dep_key}",
                )
            resolved_deps.append(key_to_id[dep_key])
            children[dep_key].append(key)
            indegree[key] += 1
        step["depends_on"] = resolved_deps

    # Kahn topological wave sort to detect cycles and expose parallel stages.
    waves: list[list[str]] = []
    ready = [step["key"] for step in normalized_steps if indegree[step["key"]] == 0]
    visited = 0
    while ready:
        wave_keys = list(ready)
        waves.append([key_to_id[k] for k in wave_keys])
        visited += len(wave_keys)
        next_ready: list[str] = []
        for key in wave_keys:
            for child in children[key]:
                indegree[child] -= 1
                if indegree[child] == 0:
                    next_ready.append(child)
        ready = next_ready

    if visited != len(normalized_steps):
        return _advice_invalid("advice_cyclic_prerequisites", "Step prerequisites contain a cycle.")

    return {"valid": True, "steps": normalized_steps, "execution_order": waves}


async def task_plan_advice(
    goal: str,
    mode: str,
    rationale: str,
    steps: list[dict[str, Any]],
    open_questions: list[str] | None = None,
    task_id: int | None = None,
) -> dict[str, Any]:
    """Read-only bounded planning helper (P23-T01): validates step graph and ordering without side effects."""
    clean_goal = _bounded_text(goal, 500)
    clean_rationale = _bounded_text(rationale, 600)
    if not clean_goal or not clean_rationale:
        return _advice_invalid("advice_invalid_request", "Goal and rationale must be non-empty.")
    if mode not in {"single_task", "task_chain"}:
        return _advice_invalid("advice_invalid_request", "Mode must be single_task or task_chain.")
    if not isinstance(steps, list) or not (1 <= len(steps) <= _ADVICE_MAX_STEPS):
        return _advice_invalid("advice_invalid_request", "Provide between 1 and 12 steps.")
    if mode == "single_task" and len(steps) != 1:
        return _advice_invalid("advice_mode_mismatch", "A single_task proposal must contain exactly one step.")
    if mode == "task_chain" and len(steps) < 2:
        return _advice_invalid("advice_mode_mismatch", "A task_chain proposal must contain at least two steps.")

    graph = _proposal_graph(steps)
    if not graph["valid"]:
        return graph
    normalized_steps = graph["steps"]
    for step in normalized_steps:
        if (reuse_id := step["reuse_task_id"]) is not None:
            existing = await _call(task_service.get(reuse_id))
            if _failed(existing):
                return existing
            step["title"] = _bounded_text(existing.title, 500)
            step["untrusted_data"] = True

    current_task_context: dict[str, Any] | None = None
    if task_id is not None:
        task_result = await _call(task_service.get(task_id))
        if _failed(task_result):
            return task_result
        dumped = _dump(task_result)
        from app.services.task_editor_drafts import read_draft

        draft = await read_draft(task_id)
        current_task_context = {
            "untrusted_data": True,
            "task_id": task_id,
            "title": _bounded_text(dumped.get("title"), 200),
            "description": _bounded_text(dumped.get("description"), 500),
            "status": _bounded_text(dumped.get("status"), 40),
            "version": dumped.get("version"),
            "editor_draft": _bounded_draft_preview(draft),
        }

    all_blockers: list[str] = []
    human_decisions: list[str] = []
    for step in normalized_steps:
        if step["human_decision"]:
            human_decisions.append(step["proposal_step_id"])
        for blocker in step["blockers"]:
            if blocker not in all_blockers:
                all_blockers.append(blocker)

    preview: dict[str, Any] = {
        "valid": True,
        "advisory_only": True,
        "persisted": False,
        "goal": clean_goal,
        "mode": mode,
        "rationale": clean_rationale,
        "steps": normalized_steps,
        "execution_order": graph["execution_order"],
        "human_decisions": human_decisions,
        "blockers": all_blockers,
        "open_questions": _bounded_list(open_questions, max_items=5, item_limit=240),
    }
    if current_task_context is not None:
        preview["current_task_context"] = current_task_context
    return preview


def register_work_task_tools() -> None:
    from app.agent.tools import TOOL_REGISTRY, tool
    from app.core.access_catalog import resolve_permission_key

    if any(
        resolve_permission_key(f"planner.task.{action}") is None for action in ("view", "create", "update", "delete")
    ):
        raise ValueError("work_task_catalog_not_registered")

    string = {"type": "string"}
    integer = {"type": "integer", "minimum": 1}
    nullable_id = {"type": ["integer", "null"], "minimum": 1}
    execution_plan_schema = {
        "type": "object",
        "description": (
            "План выполнения v1: version=1, bindings ([{name, capability из work_task_sources, resource_id, credential_pin, path}]), "
            "steps ([{name, operation (для источника см. work_task_sources), bindings, inputs, scenario_id, parameters}]), "
            "trigger ({type: 'once'|'schedule', cron, timezone}), dry_run, pay_with_own_account. "
            "Для интернета проверьте work_task_sources('web').public_search, не создавайте социальную привязку. "
            "web.search (parameters: source=exa (бесплатно) или global_web (Яндекс при доступе), query, max_results, fetch_top_n) → web.fetch → web.analyze; "
            "свяжите шаги inputs.pages по имени. Для анализа либо parameters.method=brief_v1, либо scenario_id."
        ),
        "properties": {
            "version": {"type": "integer", "enum": [1]},
            "steps": {"type": "array", "items": {"type": "object"}},
            "bindings": {"type": "array", "items": {"type": "object"}},
            "trigger": {"type": "object"},
            "social_plan": {"type": "object"},
            "dry_run": {"type": "boolean"},
            "pay_with_own_account": {"type": "boolean"},
        },
        "additionalProperties": True,
    }
    from app.integrations.catalog.task_capabilities import TaskKind

    declarations = (
        (
            "work_task_sources",
            work_task_sources,
            "Показать доступные источники выбранного типа задачи. Для явной привязки используйте "
            "binding с отдельным именем, затем work_task_preview. Каталог возможностей не даёт разрешения на запуск.",
            WRITE,
            False,
            {"task_kind": {"type": "string", "enum": [kind.value for kind in TaskKind]}},
            ["task_kind"],
        ),
        (
            "work_task_editor_draft",
            work_task_editor_draft,
            "Сохранить незавершённые настройки формы той же задачи. Читайте work_task_get; "
            "для общих полей используйте work_task_edit, для выполнения — preview/publish. "
            "Черновик не включает оплату, расписание или запуск.",
            WRITE,
            True,
            {"task_id": integer, "expected_version": integer, "fields": {"type": "object"}},
            ["task_id", "expected_version", "fields"],
        ),
        (
            "work_task_list",
            work_task_list,
            "Показать канонические задачи пространства; личные и командные.",
            READ,
            False,
            {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "before_id": {"type": ["integer", "null"], "minimum": 1},
                "view": {"type": ["string", "null"], "enum": ["mine", "team", None]},
            },
            [],
        ),
        (
            "work_task_get",
            work_task_get,
            "Прочитать одну каноническую задачу.",
            READ,
            False,
            {"task_id": integer},
            ["task_id"],
        ),
        (
            "work_task_create",
            work_task_create,
            "Создать личную или командную задачу; повтор с тем же содержанием создаёт новую.",
            "planner.task.create",
            True,
            {
                "task": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "description": string,
                        "visibility": {"type": "string", "enum": ["private", "shared", "workspace"]},
                        "priority": {"type": "string", "enum": ["low", "medium", "high", "critical"]},
                        "due_at": {"type": ["string", "null"]},
                        "due_date": {"type": ["string", "null"]},
                        "timezone": string,
                        "recurrence": {"type": ["string", "null"]},
                        "tags": {"type": "array", "items": string},
                    },
                    "required": ["title"],
                    "additionalProperties": False,
                }
            },
            ["task"],
        ),
        (
            "work_task_edit",
            work_task_edit,
            "Обновить существующую задачу (changes: expected_version, scope='occurrence', title, description, "
            "priority, status, visibility, category, tags, assignee_id, contact_id, parent_id, due_date, due_at, timezone, recurrence). "
            "Перед вызовом всегда получи актуальную expected_version через work_task_get в текущем ходе "
            "(не используй version из старых сообщений); устаревшая версия отклоняется.",
            WRITE,
            True,
            {
                "task_id": integer,
                "changes": {
                    "type": "object",
                    "properties": {
                        "expected_version": {"type": "integer", "minimum": 1},
                        "scope": {"type": "string", "enum": ["occurrence", "series"]},
                        "title": {"type": ["string", "null"]},
                        "description": {"type": ["string", "null"]},
                        "priority": {"type": ["string", "null"]},
                        "status": {"type": ["string", "null"], "enum": ["todo", "in_progress", "cancelled", None]},
                        "visibility": {"type": ["string", "null"], "enum": ["private", "shared", "workspace", None]},
                        "category": {"type": ["string", "null"]},
                        "tags": {"type": "array", "items": string},
                        "assignee_id": {"type": ["integer", "null"], "minimum": 1},
                        "contact_id": {"type": ["integer", "null"], "minimum": 1},
                        "parent_id": {"type": ["integer", "null"], "minimum": 1},
                        "due_date": {"type": ["string", "null"]},
                        "due_at": {"type": ["string", "null"]},
                        "timezone": {"type": ["string", "null"]},
                        "recurrence": {"type": ["string", "null"]},
                    },
                    "required": ["expected_version", "scope"],
                    "additionalProperties": False,
                },
            },
            ["task_id", "changes"],
        ),
        (
            "work_task_set_participant",
            work_task_set_participant,
            "Владелец задаёт роль соисполнителя и оба права целиком (по умолчанию выключены). "
            "Наблюдение доступно только за себя без дополнительных прав. enabled=false снимает роль.",
            WRITE,
            True,
            {
                "task_id": integer,
                "expected_version": integer,
                "user_id": integer,
                "role": {"type": "string", "enum": ["collaborator", "watcher"]},
                "enabled": {"type": "boolean"},
                "can_run": {"type": "boolean", "default": False},
                "can_edit_queries": {"type": "boolean", "default": False},
            },
            ["task_id", "expected_version", "user_id", "role", "enabled"],
        ),
        (
            "work_task_update_queries",
            work_task_update_queries,
            "Заменить только поисковые запросы существующего шага. Требуется право изменения запросов. "
            "Новая версия плана приостановит расписание без запуска.",
            WRITE,
            True,
            {
                "task_id": integer,
                "expected_version": integer,
                "step": string,
                "queries": {"type": "array", "items": string},
            },
            ["task_id", "expected_version", "step", "queries"],
        ),
        (
            "work_task_plan_get",
            work_task_plan_get,
            "Прочитать опубликованный план выполнения задачи (источники, шаги, сценарий, окно, триггер) без секретов.",
            READ,
            False,
            {"task_id": integer, "revision": {"type": ["integer", "null"], "minimum": 1}},
            ["task_id"],
        ),
        (
            "work_task_revisions",
            work_task_revisions,
            "Показать историю версий плана и методики задачи (источник, изменения, расхождение со сценарием).",
            READ,
            False,
            {"task_id": integer, "limit": {"type": "integer", "minimum": 1, "maximum": 50}},
            ["task_id"],
        ),
        (
            "work_task_sync_scenario",
            work_task_sync_scenario,
            "Обновить методику задачи до актуальной версии привязанного сценария (публикует новую ревизию vN+1).",
            WRITE,
            True,
            {"task_id": integer, "expected_version": integer},
            ["task_id", "expected_version"],
        ),
        (
            "work_task_instruction_template_preview",
            work_task_instruction_template_preview,
            "Посмотреть черновик инструкции по активному социальному сценарию из scenario_list. "
            "Передайте scenario_id=null для сбора без анализа. Возвращает промпт и параметры шаблона, "
            "текущую версию задачи и подпись шаблона. Ничего не сохраняет.",
            WRITE,
            False,
            {"task_id": integer, "scenario_id": nullable_id},
            ["task_id", "scenario_id"],
        ),
        (
            "work_task_instruction_template_apply",
            work_task_instruction_template_apply,
            "Сохранить рассмотренный шаблон инструкции отдельной ревизией задачи. "
            "Возьмите версию задачи и подпись шаблона из предпросмотра. "
            "Сохраняет весь промпт и параметры выбранного сценария. При scenario_id=null отключает анализ.",
            WRITE,
            True,
            {
                "task_id": integer,
                "scenario_id": nullable_id,
                "expected_version": integer,
                "expected_template_signature": {"type": ["string", "null"]},
            },
            ["task_id", "scenario_id", "expected_version", "expected_template_signature"],
        ),
        (
            "work_task_rollback_revision",
            work_task_rollback_revision,
            "Неразрушающий откат плана и методики задачи к выбранной ревизии vK (создаёт новую ревизию vN+1).",
            WRITE,
            True,
            {
                "task_id": integer,
                "target_revision": integer,
                "expected_version": integer,
            },
            ["task_id", "target_revision", "expected_version"],
        ),
        (
            "work_task_read_results",
            work_task_read_results,
            "Прочитать выводы анализа, темы, тональность, ссылки (post_evidence), собранные посты, дайджесты и web_research с цитатами и ограничениями покрытия.",
            READ,
            False,
            {
                "task_id": integer,
                "run_id": {"type": ["integer", "null"], "minimum": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "include_posts": {"type": "boolean"},
            },
            ["task_id"],
        ),
        (
            "work_task_preview",
            work_task_preview,
            "Проверить ExecutionPlan v1 без записи и запуска. Для выбранных источников VK можно передать только "
            "social_plan с source_scope=selected, source_ids, vk_access, window, trigger и необязательным "
            "scenario_id для анализа. Тогда execution_plan содержит полный план для публикации.",
            WRITE,
            False,
            {"task_id": integer, "plan": execution_plan_schema},
            ["task_id", "plan"],
        ),
        (
            "work_task_results",
            work_task_results,
            "Получить разрешённые идентификаторы артефактов запуска и покрытие источников; для текстов используйте work_task_read_results.",
            READ,
            False,
            {"run_id": integer},
            ["run_id"],
        ),
        (
            "work_task_publish",
            work_task_publish,
            "Сохранить полный ExecutionPlan v1. Без launch_request_key только сохраняет план без запуска. "
            "С launch_request_key сохраняет и сразу запускает по этому ключу: одно подтверждение покрывает "
            "оплату со своего аккаунта, сохранение и запуск, а повтор ключа возвращает тот же план и запуск. "
            "Включение расписания выполняет work_task_schedule.",
            WRITE,
            True,
            {
                "task_id": integer,
                "expected_version": integer,
                "plan": execution_plan_schema,
                "launch_request_key": {
                    "type": ["string", "null"],
                    "description": "Stable key for one confirmed save-and-launch; omit or null to only save the plan.",
                },
            },
            ["task_id", "expected_version", "plan"],
        ),
        (
            "work_task_pause",
            work_task_pause,
            "Приостановить задачу с комментарием (и опционально выключить её расписание).",
            WRITE,
            True,
            {
                "task_id": integer,
                "expected_version": integer,
                "comment": string,
                "pause_schedule": {"type": "boolean"},
            },
            ["task_id", "expected_version", "comment"],
        ),
        (
            "work_task_cancel_run",
            work_task_cancel_run,
            "Остановить (отменить) активный запуск задачи.",
            WRITE,
            True,
            {"task_id": integer, "run_id": integer},
            ["task_id", "run_id"],
        ),
        (
            "work_task_delete_results",
            work_task_delete_results,
            "Удалить результаты задачи (kind='analysis'|'collected'|'all', опционально item_id), сохраняя общие данные других задач.",
            WRITE,
            True,
            {
                "task_id": integer,
                "kind": {"type": "string", "enum": ["analysis", "collected", "all"]},
                "item_id": {"type": ["integer", "null"], "minimum": 1},
            },
            ["task_id", "kind"],
        ),
        (
            "work_task_complete",
            work_task_complete,
            "Завершить работу по задаче с ожидаемой версией; повторное завершение читает преемника.",
            WRITE,
            True,
            {"task_id": integer, "expected_version": {"type": "integer", "minimum": 1}},
            ["task_id", "expected_version"],
        ),
        (
            "work_task_close_preview",
            work_task_close_preview,
            "Показать, что закроет подтверждение: преемника, расписания и уже принятый прогон.",
            WRITE,
            False,
            {"task_id": integer},
            ["task_id"],
        ),
        (
            "work_task_close",
            work_task_close,
            "Закрыть задачу по подписанному токену предпросмотра; расписания выключаются, чеки сохраняются.",
            WRITE,
            True,
            {"task_id": integer, "confirmation": string},
            ["task_id", "confirmation"],
        ),
        (
            "work_task_reopen_preview",
            work_task_reopen_preview,
            "Показать, что вернёт открытие; отдельный выбор — включить ли приостановленное расписание.",
            WRITE,
            False,
            {"task_id": integer, "reactivate_schedule": {"type": "boolean"}},
            ["task_id"],
        ),
        (
            "work_task_reopen",
            work_task_reopen,
            "Открыть закрытую задачу по подписанному токену; повтор не создаёт новых эффектов.",
            WRITE,
            True,
            {
                "task_id": integer,
                "confirmation": string,
                "reactivate_schedule": {"type": "boolean"},
            },
            ["task_id", "confirmation"],
        ),
        (
            "work_task_schedule",
            work_task_schedule,
            "Приостановить или включить расписание опубликованной ревизии; ручной запуск остаётся отдельно.",
            WRITE,
            True,
            {
                "task_id": integer,
                "enabled": {"type": "boolean"},
                "revision": {"type": "integer", "minimum": 1},
                "expected_version": {"type": "integer", "minimum": 1},
            },
            ["task_id", "enabled", "revision", "expected_version"],
        ),
        (
            "work_task_delete_preview",
            work_task_delete_preview,
            "Показать, что удалит подтверждение: вхождения, расписания, очереди, чеки.",
            "planner.task.delete",
            False,
            {"task_id": integer, "scope": {"type": "string", "enum": ["occurrence", "series"]}},
            ["task_id", "scope"],
        ),
        (
            "work_task_delete",
            work_task_delete,
            "Удалить вхождение или серию по подписанному токену предпросмотра.",
            "planner.task.delete",
            True,
            {
                "task_id": integer,
                "scope": {"type": "string", "enum": ["occurrence", "series"]},
                "confirmation": string,
            },
            ["task_id", "scope", "confirmation"],
        ),
        (
            "work_task_run",
            work_task_run,
            "Запустить вручную. Передай expected_revision из подтверждённого плана. Повтор ключа возвращает тот же чек.",
            WRITE,
            True,
            {"task_id": integer, "request_key": {"type": "string"}, "expected_revision": integer},
            ["task_id", "request_key"],
        ),
        (
            "work_task_runs",
            work_task_runs,
            "Показать чеки прогонов задачи от новых к старым.",
            READ,
            False,
            {
                "task_id": integer,
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "before_id": {"type": ["integer", "null"], "minimum": 1},
            },
            ["task_id"],
        ),
        (
            "work_task_actions",
            work_task_actions,
            "Доступные действия и ожидающие решения по задаче.",
            READ,
            False,
            {"task_id": integer},
            ["task_id"],
        ),
        (
            "work_task_decision_preview",
            work_task_decision_preview,
            "Подготовить решение по задаче: возвращает подписанный токен подтверждения.",
            WRITE,
            False,
            {
                "task_id": integer,
                "reference": string,
                "outcome": {"type": "string", "enum": ["accepted", "rejected"]},
            },
            ["task_id", "reference", "outcome"],
        ),
        (
            "work_task_decide",
            work_task_decide,
            "Закрыть ожидающее решение предпросмотра; повтор с тем же исходом идемпотентен.",
            WRITE,
            True,
            {"task_id": integer, "confirmation": string, "reason": string},
            ["task_id", "confirmation"],
        ),
        (
            "work_task_resolve_legacy",
            work_task_resolve_legacy,
            "Перевести устаревшую ссылку в каноническую задачу через её отображение.",
            READ,
            False,
            {"namespace": {"type": "string"}, "legacy_id": integer},
            ["namespace", "legacy_id"],
        ),
        (
            "work_task_run_window",
            work_task_run_window,
            "Получить сводку запусков задач за скользящее окно (по умолчанию 24 часа).",
            READ,
            False,
            {
                "hours": {"type": "integer", "minimum": 1, "maximum": 168},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "before_at": {"type": ["string", "null"]},
                "before_id": {"type": ["integer", "null"], "minimum": 1},
            },
            [],
        ),
    )
    for name, handler, description, permission, confirm, properties, required in declarations:
        if name in TOOL_REGISTRY:
            continue
        tool(
            name=name,
            description=description,
            parameters={
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
            required_permission=permission,
            confirm=confirm,
        )(handler)
    from app.agent.toolset.linked_drafts import DRAFT_STEP, task_plan_drafts

    if "task_plan_drafts" not in TOOL_REGISTRY:
        tool(
            name="task_plan_drafts",
            description=(
                "Показать связанные личные черновики перед созданием с подтверждением. "
                "Передай 2–12 шагов. Для существующей исходной карточки укажи reuse_task_id. "
                "В чате карточки обязательна именно она. В depends_on укажи только ключи шагов. "
                "Публикация, доступ, расписание и запуск не входят в действие."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "steps": {"type": "array", "items": DRAFT_STEP},
                    "review": {"type": "object"},
                },
                "required": ["steps"],
                "additionalProperties": False,
            },
            required_permission="planner.task.create",
            confirm=True,
        )(task_plan_drafts)
    from app.agent.toolset.assisted_launch import (
        LAUNCH_OPERATIONS,
        task_launch_confirm,
        task_launch_preview,
        task_resource_handoff,
    )

    if "task_resource_handoff" not in TOOL_REGISTRY:
        tool(
            name="task_resource_handoff",
            description=(
                "Проверить доступные и недостающие ресурсы задачи по каталогу операций во время выполнения "
                "и вернуть ссылку на существующий диалог подключения (T08) без выдачи прав и без запуска. "
                "Сохраняет текущий черновик. Неподдерживаемые операции и запись без поддержки отклоняются."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": ["integer", "null"], "minimum": 1, "maximum": 2**31 - 1},
                    "operation": {"type": ["string", "null"]},
                    "task_kind": {"type": ["string", "null"], "enum": [*[kind.value for kind in TaskKind], None]},
                    "direction": {"type": "string", "enum": ["read", "write"]},
                },
                "required": [],
                "additionalProperties": False,
            },
            required_permission=WRITE,
            confirm=False,
        )(task_resource_handoff)
    if "task_launch_preview" not in TOOL_REGISTRY:
        tool(
            name="task_launch_preview",
            description=(
                "Показать точный предпросмотр запуска задачи до подтверждения: версии задачи и плана, "
                "подключённые входы и зависимости, эффекты, стоимость и блокеры (включая ссылку T08 при "
                "нехватке источника). Ничего не меняет и не запускает; для одиночной задачи указывает стандартный поток."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": "integer", "minimum": 1, "maximum": 2**31 - 1},
                    "operation": {"type": "string", "enum": list(LAUNCH_OPERATIONS)},
                },
                "required": ["task_id"],
                "additionalProperties": False,
            },
            required_permission=READ,
            confirm=False,
        )(task_launch_preview)
    if "task_launch_confirm" not in TOOL_REGISTRY:
        tool(
            name="task_launch_confirm",
            description=(
                "Подготовить одноразовое подтверждение запуска связанной задачи (T09: activate, pause, retry, cancel) "
                "после предпросмотра task_launch_preview. Передайте точные task_id, operation, expected_version "
                "и expected_revision. Платформа покажет серверный предпросмотр и кнопку подтверждения; "
                "выдача доступа сама по себе запуск не начинает."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": "integer", "minimum": 1, "maximum": 2**31 - 1},
                    "operation": {"type": "string", "enum": list(LAUNCH_OPERATIONS)},
                    "expected_version": {"type": "integer", "minimum": 1, "maximum": 2**31 - 1},
                    "expected_revision": {"type": "integer", "minimum": 1, "maximum": 2**31 - 1},
                    "review": {"type": "object"},
                },
                "required": ["task_id", "operation", "expected_version", "expected_revision"],
                "additionalProperties": False,
            },
            required_permission=WRITE,
            confirm=True,
        )(task_launch_confirm)
    if "task_plan_advice" not in TOOL_REGISTRY:
        step_schema = {
            "type": "object",
            "properties": {
                **DRAFT_STEP["properties"],
                "goal": {"type": "string"},
                "inputs": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "human_decision": {"type": "boolean"},
                "independent_retries": {"type": "boolean"},
                "blockers": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "reusable_ref": {"type": ["string", "null"]},
            },
            "required": ["key", "title", "output"],
            "additionalProperties": False,
        }
        tool(
            name="task_plan_advice",
            description=(
                "Проверить и структурировать совет «одна задача или цепочка» без сохранения, "
                "изменения задач, черновиков, подписок и без запуска. Возвращает порядок шагов, "
                "параллельные ветки, решения человека и блокеры с локальными ID предложения."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "goal": {"type": "string"},
                    "mode": {"type": "string", "enum": ["single_task", "task_chain"]},
                    "rationale": {"type": "string"},
                    "steps": {
                        "type": "array",
                        "items": step_schema,
                    },
                    "open_questions": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "task_id": {"type": ["integer", "null"], "minimum": 1},
                },
                "required": ["goal", "mode", "rationale", "steps"],
                "additionalProperties": False,
            },
            required_permission=READ,
            confirm=False,
        )(task_plan_advice)
