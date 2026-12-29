"""Validate a complete dependency edit and inspect prerequisites without activating tasks.

Apply in the same transaction as draft creation. Only the successor's requirements
change, so only its version advances (once per batch). Edges are occurrence-local.
A deleted predecessor leaves a permanent, opaque blocker on that occurrence.
"""

from datetime import datetime, timezone
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal

from pydantic import Field, StrictInt, model_validator
from sqlalchemy import select
from sqlalchemy.orm import defer

from app.core.database import with_db_session
from app.core.pii import PIIError
from app.models import CollectedItem
from app.models.planner import TaskDecision, TaskDependency, TaskRun
from app.schemas.business import BusinessSchema
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_results import visible_artifacts
from app.types import ActionType

Positive = Annotated[StrictInt, Field(gt=0, le=2**31 - 1)]
ArtifactKind = Literal["collected", "analysis", "digest"]
Requirement = Literal["success", "accepted", "rejected", "collected", "analysis", "digest"]
State = Literal["satisfied", "pending", "denied", "skipped", "unavailable"]
DECISIONS = {"accepted", "rejected"}


class ResultPin(BusinessSchema):
    revision: Positive
    run_id: Positive
    artifact_id: Positive


class ResolvedInput(ResultPin):
    task_id: Positive
    kind: ArtifactKind


class DependencyChange(BusinessSchema):
    operation: Literal["add", "edit", "remove"]
    successor_id: Positive
    predecessor_id: Positive
    requires: Requirement | None = None
    decision_id: Positive | None = None
    pin: ResultPin | None = None

    @model_validator(mode="after")
    def validate_requirement(self):
        if self.successor_id == self.predecessor_id:
            raise ValueError("dependency_self_link")
        if (self.operation == "remove") != (self.requires is None):
            raise ValueError("dependency_requirement_required")
        if self.decision_id is not None and self.requires not in DECISIONS:
            raise ValueError("invalid_dependency_decision")
        if self.pin is not None and self.requires not in {"collected", "analysis", "digest"}:
            raise ValueError("invalid_dependency_pin")
        return self


class DependencyEdit(BusinessSchema):
    expected_versions: dict[Positive, Positive]
    changes: list[DependencyChange] = Field(min_length=1)


class RequirementStatus(BusinessSchema):
    state: State
    predecessor_id: int | None = None
    requires: Requirement | None = None
    resolved: ResolvedInput | None = None
    reason: Literal["prerequisite_unavailable"] | None = None


class DependencyReport(BusinessSchema):
    state: State
    requirements: list[RequirementStatus]


def _validate_graph(existing, changes):
    pairs = set(existing)
    touched = set()
    for change in changes:
        pair = (change.successor_id, change.predecessor_id)
        if pair in touched or (change.operation == "add" and pair in pairs):
            raise PlannerConflict("duplicate_dependency")
        touched.add(pair)
        if change.operation != "add" and pair not in pairs:
            raise PlannerUnavailable("dependency_unavailable")
        if change.operation == "remove":
            pairs.remove(pair)
        else:
            pairs.add(pair)
    graph = TopologicalSorter()
    for successor, predecessor in pairs:
        graph.add(successor, predecessor)
    try:
        graph.prepare()
    except CycleError:
        raise PlannerConflict("dependency_cycle") from None


async def _decision_state(session, identity, task, requirement):
    if requirement.decision_id is None:
        return "pending"
    if not task_service.action_allowed(identity, ActionType.UPDATE):
        return "unavailable"
    # Match the local review ledger's reviewer and revision boundary. Never read review text.
    row = (
        await session.execute(
            select(TaskDecision.outcome, TaskDecision.expires_at, TaskDecision.decided_at).where(
                TaskDecision.tenant_id == identity[0],
                TaskDecision.task_id == task.id,
                TaskDecision.task_version == task.version,
                TaskDecision.id == requirement.decision_id,
                TaskDecision.reviewer_id == identity[1],
            )
        )
    ).one_or_none()
    if row is None:
        return "unavailable"
    if row.outcome is None:
        return "pending" if row.expires_at > datetime.now(timezone.utc) and task.status != "done" else "unavailable"
    if row.decided_at > row.expires_at:
        return "unavailable"
    if row.outcome == requirement.requires:
        return "satisfied"
    return "denied" if row.outcome == "rejected" else "skipped"


def _has_digest_provenance(result, artifact_id):
    # visible_artifacts checks the viewer's grants but drops source IDs from its
    # projection. An empty source set would pass that subset check vacuously.
    matches = [
        ref
        for group in result.get("artifacts", {}).values()
        for ref in group
        if ref.get("kind") == "digest" and ref.get("id") == artifact_id
    ]
    if len(matches) != 1 or type(matches[0]["id"]) is not int:
        return False
    sources = matches[0].get("source_ids")
    return isinstance(sources, list) and bool(sources) and all(type(value) is int and value > 0 for value in sources)


async def _visible_pin(session, identity, task, kind, pin):
    latest = await execution_plan_service._revision(session, task)
    if latest is None or latest.revision != pin.revision:
        return False
    run = await session.scalar(
        select(TaskRun)
        .where(
            TaskRun.tenant_id == identity[0],
            TaskRun.task_id == task.id,
            TaskRun.revision == pin.revision,
            TaskRun.id == pin.run_id,
            TaskRun.status == "done",
        )
        .options(defer(TaskRun.checkpoint_encrypted))
        .execution_options(populate_existing=True)
    )
    if not run or not run.admitted_inputs_encrypted or not isinstance(run.result, dict):
        return False
    if run.result.get("coverage", "complete") != "complete":
        return False
    try:
        if kind == "digest" and not _has_digest_provenance(run.result, pin.artifact_id):
            return False
        # A task collaborator's history view alone is not a source grant for another task.
        artifacts = await visible_artifacts(session, run, identity)
    except (PIIError, PermissionError, ValueError, AttributeError, KeyError, TypeError):
        return False
    if not any(item.get("kind") == kind and item.get("id") == pin.artifact_id for item in artifacts):
        return False
    if kind == "collected":
        # Retention can leave a deduplication tombstone.
        return (
            await session.scalar(
                select(CollectedItem.id).where(
                    CollectedItem.tenant_id == identity[0],
                    CollectedItem.id == pin.artifact_id,
                    CollectedItem.selection_status.is_distinct_from("deleted"),
                )
            )
            is not None
        )
    return True


def _unavailable():
    return RequirementStatus(state="unavailable", reason="prerequisite_unavailable")


async def _evaluate(session, identity, edge):
    if edge.predecessor_id is None:
        return _unavailable()
    try:
        task = await task_service._task(session, edge.predecessor_id, identity)
    except PlannerUnavailable:
        return _unavailable()
    resolved = None
    if task.status == "cancelled":
        state = "skipped"
    elif edge.requires == "success":
        state = "satisfied" if task.status == "done" else "pending"
    elif edge.requires in DECISIONS:
        state = await _decision_state(session, identity, task, edge)
    elif edge.run_id is None:
        state = "pending"
    elif await _visible_pin(session, identity, task, edge.requires, edge):
        state = "satisfied"
        resolved = ResolvedInput(
            task_id=task.id,
            revision=edge.revision,
            run_id=edge.run_id,
            kind=edge.requires,
            artifact_id=edge.artifact_id,
        )
    else:
        state = "unavailable"
    if state == "unavailable":
        return _unavailable()
    return RequirementStatus(state=state, predecessor_id=task.id, requires=edge.requires, resolved=resolved)


class TaskDependencyService:
    @with_db_session
    async def apply(self, edit: DependencyEdit, *, session=None) -> dict[int, int]:
        # Planner writes hold the exclusive tenant lock until commit. Read the
        # graph only after acquiring it, including for disjoint endpoint pairs.
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        if not task_service.action_allowed(identity, ActionType.VIEW):
            raise PermissionError("task_view_denied")
        successors = {change.successor_id for change in edit.changes}
        endpoints = successors | {change.predecessor_id for change in edit.changes}
        if endpoints != edit.expected_versions.keys():
            raise PlannerConflict("dependency_versions_required")
        tasks = {}
        for task_id in sorted(endpoints):
            task = await task_service._task(session, task_id, identity, lock=True)
            version = edit.expected_versions[task_id]
            if task.version != version:
                raise PlannerConflict("stale_version")
            if task_id in successors:
                task_service._editable(task, version)
            tasks[task_id] = task

        edges = await session.scalars(
            select(TaskDependency)
            .where(TaskDependency.tenant_id == identity[0], TaskDependency.predecessor_id.is_not(None))
            .execution_options(populate_existing=True)
        )
        existing = {(edge.successor_id, edge.predecessor_id): edge for edge in edges}
        _validate_graph(existing, edit.changes)
        for change in edit.changes:
            task = tasks[change.predecessor_id]
            if change.pin and not await _visible_pin(session, identity, task, change.requires, change.pin):
                raise PlannerUnavailable("dependency_input_unavailable")
            if change.decision_id is not None and (
                task.id in successors or await _decision_state(session, identity, task, change) == "unavailable"
            ):
                raise PlannerUnavailable("dependency_decision_unavailable")

        # No writes precede validation, even if a draft owner catches an invalid edit.
        for change in edit.changes:
            pair = (change.successor_id, change.predecessor_id)
            if change.operation == "remove":
                await session.delete(existing[pair])
                continue
            if change.operation == "add":
                edge = TaskDependency(tenant_id=identity[0], successor_id=pair[0], predecessor_id=pair[1])
                session.add(edge)
            else:
                edge = existing[pair]
            edge.requires = change.requires
            edge.decision_id = change.decision_id
            edge.revision = change.pin.revision if change.pin else None
            edge.run_id = change.pin.run_id if change.pin else None
            edge.artifact_id = change.pin.artifact_id if change.pin else None
        for task_id in successors:
            tasks[task_id].version += 1
        await session.flush()
        return {task_id: tasks[task_id].version for task_id in successors}

    @with_db_session
    async def inspect(self, task_id: int, *, session=None) -> DependencyReport:
        identity = await task_service.action_actor(session, ActionType.VIEW)
        await task_service._task(session, task_id, identity)
        edges = await session.scalars(
            select(TaskDependency)
            .where(TaskDependency.tenant_id == identity[0], TaskDependency.successor_id == task_id)
            .order_by(TaskDependency.id)
            .execution_options(populate_existing=True)
        )
        requirements = [await _evaluate(session, identity, edge) for edge in edges]
        states = {item.state for item in requirements}
        state = next((item for item in ("unavailable", "denied", "skipped", "pending") if item in states), "satisfied")
        return DependencyReport(state=state, requirements=requirements)


dependency_service = TaskDependencyService()
