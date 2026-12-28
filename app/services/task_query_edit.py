"""Versioned, query-only edits over an immutable execution graph."""

import json

from pydantic import Field
from sqlalchemy import select

from app.core.database import with_db_session
from app.core.pii import decrypt_pii, encrypt_pii
from app.models.planner import TaskTrigger
from app.models.planner.execution_plan import TaskPlanBinding, TaskPlanRevision
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from app.services.planner.canonical_tasks import task_service
from app.services.planner.contracts import TaskVersion
from app.services.task_execution_plans import (
    PlanReference,
    _binding_values,
    _encode,
    execution_plan_service,
    validate_authored_parameters,
)
from app.types import ActionType


class QueryEdit(TaskVersion):
    step: str = Field(min_length=1, max_length=64)
    queries: list[str] = Field(min_length=1, max_length=50)


def _targets(plan):
    """Yield only existing search fields. No new steps, providers or scope."""
    for step in plan["steps"]:
        parameters = step.get("parameters") or {}
        if step["operation"] == "web.search":
            yield step["name"], parameters, "query"
        elif step["operation"] in {"social.collect", "social.cached"}:
            collection = (plan.get("social_plan") or parameters).get("collection")
            if collection is not None:
                yield step["name"], collection, "queries"
                discovery = collection.get("discovery") or {}
                if discovery.get("queries"):
                    yield step["name"] + ".discovery", discovery, "queries"


def editable_queries(stored):
    plan = json.loads(decrypt_pii(stored.definition_encrypted))["plan"]
    return [
        {"step": name, "queries": [block[field]] if field == "query" else block.get(field, [])}
        for name, block, field in _targets(plan)
    ]


@with_db_session
async def edit_queries(task_id, request: QueryEdit, session=None):
    identity = await task_service.action_actor(session, ActionType.UPDATE)
    task = await task_service.query_edit_task(session, task_id, identity)
    task_service._editable(task, request.expected_version)
    stored = await execution_plan_service._revision(session, task)
    if stored is None:
        raise ExecutionPlanError("plan_revision_unavailable")
    definition = json.loads(decrypt_pii(stored.definition_encrypted))
    queries = [value.strip() for value in request.queries]
    if any(not value or "\x00" in value or "\n" in value for value in queries):
        raise ExecutionPlanError("invalid_queries")
    for name, block, field in _targets(definition["plan"]):
        if name == request.step:
            if field == "query" and len(queries) != 1:
                raise ExecutionPlanError("invalid_queries")
            block[field] = queries[0] if field == "query" else queries
            break
    else:
        raise ExecutionPlanError("invalid_queries")
    plan = parse_execution_plan(_encode(definition["plan"]))
    validate_authored_parameters(plan)
    revision = stored.revision + 1
    previous = definition.get("revision_meta") or {}
    definition["revision_meta"] = {
        "source": "query_edit",
        "actor_user_id": identity[1],
        "is_task_override": bool(previous.get("is_task_override")),
    }
    session.add(
        TaskPlanRevision(
            tenant_id=task.tenant_id,
            task_id=task.id,
            revision=revision,
            scheduled_principal_id=stored.scheduled_principal_id,
            definition_encrypted=encrypt_pii(_encode(definition)),
        )
    )
    await session.flush()
    session.add_all(
        TaskPlanBinding(
            tenant_id=task.tenant_id, task_id=task.id, revision=revision, name=binding.name, **_binding_values(binding)
        )
        for binding in plan.bindings
    )
    # An edit never activates or silently redirects automated spending.
    trigger = await session.scalar(
        select(TaskTrigger)
        .where(TaskTrigger.tenant_id == task.tenant_id, TaskTrigger.task_id == task.id)
        .with_for_update()
    )
    if trigger is not None:
        trigger.enabled = False
        trigger.next_due_at = trigger.search_hold = trigger.search_from = None
        trigger.revision = revision
    task.version += 1
    await session.flush()
    return PlanReference(task.id, revision, task.version)
