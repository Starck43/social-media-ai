"""Task-card presentation and versioned edits over the T05 dependency service."""

from graphlib import TopologicalSorter

from sqlalchemy import and_, select

from app.core.database import async_session_maker
from app.models.planner import Task, TaskDependency
from app.services.planner.canonical_tasks import task_service
from app.services.planner.dependencies import (
    DECISIONS,
    DependencyChange,
    DependencyEdit,
    RequirementStatus,
    ResultPin,
    dependency_service,
)
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.services.task_run_prerequisites import activation_service
from app.services.workspace.task_hub import authorized_card_row
from app.services.workspace.task_results_view import selected_run_displayed
from app.types import ActionType

CHOICE_PAGE = 50
MAX_TASKS = 32
MAX_EDGES = 64
# Internal budgets also cover candidates whose link T05 eventually redacts.
MAX_INSPECTIONS = MAX_TASKS * 2
MAX_REQUIREMENTS = MAX_EDGES * 2


class ProcessUnavailable(Exception):
    """Authorization work exhausted. Do not disclose the reason to the reader."""


class ProcessTooLarge(Exception):
    """Do not present a partial process as complete."""


CONDITIONS = {
    "success": "Завершение задачи",
    "accepted": "Согласование",
    "rejected": "Отказ в согласовании",
    "collected": "Собранный материал",
    "analysis": "Результат анализа",
    "digest": "Дайджест",
}


def _card_scope(identity):
    tenant, actor, role = identity
    return and_(Task.tenant_id == tenant, Task.recurrence_source == "planner", task_service.visibility(actor, role))


async def _card_report(session, identity, task_id):
    """Keep opaque blockers when the planner can see a task outside the card scope."""
    report = await dependency_service.inspect(task_id, session=session)
    predecessors = {item.predecessor_id for item in report.requirements if item.predecessor_id is not None}
    if not predecessors:
        return report
    allowed = set(await session.scalars(select(Task.id).where(_card_scope(identity), Task.id.in_(predecessors))))
    if allowed != predecessors:
        report.requirements = [
            (
                item
                if item.predecessor_id in allowed
                else RequirementStatus(state="unavailable", reason="prerequisite_unavailable")
            )
            for item in report.requirements
        ]
        report.state = "unavailable"
    return report


async def _incoming(session, tenant, task_id, limit):
    incoming = await session.scalars(
        select(TaskDependency.id)
        .where(TaskDependency.tenant_id == tenant, TaskDependency.successor_id == task_id)
        .limit(limit + 1)
    )
    count = len(incoming.all())
    if count > limit:
        raise ProcessUnavailable
    return count


async def _editor(session, identity, task, parents, editing, before, masked):
    if not task_service.action_allowed(identity, ActionType.UPDATE) or not await task_service._can_edit(
        session, task, identity
    ):
        return {}
    try:
        task_service._editable(task, task.version)
    except PlannerConflict:
        return {}
    if masked and not parents:
        return {}
    if not editing:
        return {"can_edit_process": True}
    tenant = identity[0]
    # Page through authorized candidates by ID. Encrypted titles are filtered
    # locally by the shared searchable picker on each page.
    fields = (
        Task.id,
        Task.version,
        Task.title_encrypted.label("title"),
        Task.owner_user_id,
        Task.assignee_id,
        Task.visibility,
    )
    query = select(*fields).where(_card_scope(identity))
    existing = {}
    if parents:
        rows = await session.execute(query.where(Task.id.in_(parents)))
        for row in rows:
            if await task_service._can_edit(session, row, identity):
                existing[row.id] = list(CONDITIONS)
        bindings = await session.scalars(
            select(TaskDependency).where(
                TaskDependency.tenant_id == tenant,
                TaskDependency.successor_id == task.id,
                TaskDependency.predecessor_id.in_(existing),
            )
        )
        for edge in bindings:
            if edge.decision_id is not None:
                existing[edge.predecessor_id] = [key for key in CONDITIONS if key in DECISIONS]
            elif edge.run_id is not None:
                existing[edge.predecessor_id] = [edge.requires]

    query = query.where(Task.id.not_in(parents | {task.id}))
    if before is not None:
        query = query.where(Task.id < before)
    full = len(parents) >= MAX_REQUIREMENTS
    page = (
        [] if masked or full else (await session.execute(query.order_by(Task.id.desc()).limit(CHOICE_PAGE + 1))).all()
    )
    choices = [
        (f"{row.id}:{row.version}", f"№{row.id} · {row.title}", "")
        for row in page[:CHOICE_PAGE]
        if await task_service._can_edit(session, row, identity)
    ]
    return {
        "can_edit_process": True,
        "editing": True,
        "editable_edges": existing,
        "choices": choices,
        "masked": masked,
        "full": full,
        "before": before,
        "next_page": page[CHOICE_PAGE - 1].id if len(page) > CHOICE_PAGE else None,
    }


async def _component(session, identity, task_id, inspect, parents):
    tenant = identity[0]
    component = set()
    frontier = {task_id}
    while frontier:
        component.update(frontier)
        neighbors = set()
        for node_id in sorted(frontier):
            neighbors.update(await inspect(node_id))
        candidates = await session.scalars(
            select(TaskDependency.successor_id)
            .join(Task, Task.id == TaskDependency.successor_id)
            .where(
                TaskDependency.tenant_id == tenant,
                TaskDependency.predecessor_id.in_(frontier),
                _card_scope(identity),
            )
            .limit(MAX_REQUIREMENTS + 1)
        )
        successors = candidates.all()
        if len(successors) > MAX_REQUIREMENTS:
            raise ProcessUnavailable
        for candidate in sorted(set(successors) - component):
            if frontier.intersection(await inspect(candidate)):
                neighbors.add(candidate)
                if len(component | neighbors) > MAX_TASKS:
                    raise ProcessTooLarge
        frontier = neighbors - component
        if len(component) + len(frontier) > MAX_TASKS or sum(len(parents[n]) for n in component) > MAX_EDGES:
            raise ProcessTooLarge

    return component


REQUIREMENT_STATES = {
    "satisfied": ("Условие выполнено", "success"),
    "pending": ("Ожидание", "muted"),
    "denied": ("В согласовании отказано", "danger"),
    "skipped": ("Ветка пропущена", "muted"),
    "unavailable": ("Недоступно", "warning"),
}


async def _runtime(session, identity, tasks, reports, allow_results):
    """Link to existing task actions only when their own projections authorize them."""
    activations = {}
    decisions = set()
    results = {}
    for node, task in tasks.items():
        requirements = reports[node].requirements
        if not requirements:
            continue
        if reports[node].state != "unavailable":
            activation = await activation_service.for_card(session, task, identity)
            if activation:
                activations[node] = activation
        for edge in requirements:
            parent = edge.predecessor_id
            if parent is None:
                continue
            if edge.resolved and allow_results:
                key = (parent, edge.resolved.run_id)
                if key not in results:
                    results[key] = await selected_run_displayed(session, identity, *key)
            # T05 validates the reviewer's identity, version, rights and expiry.
            # An unbound approval also reports pending, but has no decision to open.
            if (
                edge.requires in DECISIONS
                and edge.state == "pending"
                and tasks[parent].status in {"todo", "in_progress"}
            ):
                bound = await session.scalar(
                    select(TaskDependency.decision_id.is_not(None)).where(
                        TaskDependency.tenant_id == identity[0],
                        TaskDependency.successor_id == node,
                        TaskDependency.predecessor_id == parent,
                    )
                )
                if bound:
                    decisions.add((node, parent))
    return {
        "activations": activations,
        "decision_links": decisions,
        "result_links": results,
        "requirement_states": REQUIREMENT_STATES,
    }


async def process_layout(task_id: int, *, editing=False, before=None, allow_results=False) -> dict:
    """Discover successors by ID only. Follow an edge only when inspect exposes it."""
    reports = {}
    parents = {}

    async with async_session_maker() as session:
        identity, task = await authorized_card_row(session, task_id, member_channel="web")
        if task.recurrence_source != "planner":
            raise PlannerUnavailable("task_unavailable")
        tenant = identity[0]
        remaining = MAX_REQUIREMENTS

        async def inspect(node_id):
            nonlocal remaining
            if node_id not in reports:
                if len(reports) >= MAX_INSPECTIONS:
                    raise ProcessUnavailable
                # Inspect resolves every incoming edge. Bound that work before
                # reading any pins while the shared planner lock is held.
                remaining -= await _incoming(session, tenant, node_id, remaining)
                report = await _card_report(session, identity, node_id)
                reports[node_id] = report
                parents[node_id] = {r.predecessor_id for r in report.requirements if r.predecessor_id is not None}
            return parents[node_id]

        # The card can still repair its own incoming links when downstream
        # branches exceed the display or traversal budgets.
        await inspect(task_id)
        masked = any(item.predecessor_id is None for item in reports[task_id].requirements)
        editor = await _editor(session, identity, task, parents[task_id], editing, before, masked)
        if editor.get("editing"):
            component = {task_id} | parents[task_id]
        else:
            try:
                component = await _component(session, identity, task_id, inspect, parents)
            except ProcessTooLarge:
                return {"too_large": True, **editor}
            except ProcessUnavailable:
                return {"unavailable": True, **editor}
        tasks = {
            row.id: row
            for row in await session.scalars(select(Task).where(_card_scope(identity), Task.id.in_(component)))
        }

        runtime = {} if editor.get("editing") else await _runtime(session, identity, tasks, reports, allow_results)
        display = {
            node: {"id": node, "title": row.title_encrypted, "version": row.version, "status": row.status}
            for node, row in tasks.items()
        }

    stages = []
    if not editor.get("editing"):
        graph = TopologicalSorter({node_id: parents[node_id] for node_id in component})
        graph.prepare()
        while graph.is_active():
            ready = sorted(graph.get_ready())
            stages.append(ready)
            graph.done(*ready)
    return {
        "task_id": task_id,
        "stages": stages,
        "tasks": display,
        **runtime,
        "reports": {node_id: reports[node_id] for node_id in component if node_id in reports},
        "conditions": CONDITIONS,
        **editor,
    }


async def save_process_edge(task_id, form):
    """Apply one visible change. Binding identifiers never come from the client."""
    fields = {"_csrf", "operation", "expected_version", "predecessor", "requires"}
    if set(form) != fields or not all(isinstance(value, str) for value in form.values()):
        raise ValueError("invalid_form")
    before, version = form["predecessor"].split(":")
    predecessor_id = int(before)
    operation = form["operation"]
    change = DependencyChange(
        operation=operation,
        predecessor_id=predecessor_id,
        successor_id=task_id,
        requires=None if operation == "remove" else form["requires"],
    )
    versions = {task_id: int(form["expected_version"]), predecessor_id: int(version)}
    async with async_session_maker() as session, session.begin():
        # Take the planner writer lock before inspecting. Never upgrade a
        # shared lock after another editor has taken a shared lock too.
        identity, task = await authorized_card_row(session, task_id, member_channel="web", edit=True)
        if task.recurrence_source != "planner" or not await session.scalar(
            select(Task.id).where(_card_scope(identity), Task.id == predecessor_id)
        ):
            raise PlannerUnavailable("dependency_unavailable")
        await _incoming(session, identity[0], task_id, MAX_REQUIREMENTS)
        report = await _card_report(session, identity, task_id)
        if operation == "add":
            if len(report.requirements) >= MAX_REQUIREMENTS or any(
                item.predecessor_id is None for item in report.requirements
            ):
                raise PlannerUnavailable("dependency_unavailable")
        else:
            if not any(item.predecessor_id == predecessor_id for item in report.requirements):
                raise PlannerUnavailable("dependency_unavailable")
            if operation == "edit":
                edge = await session.scalar(
                    select(TaskDependency).where(
                        TaskDependency.tenant_id == identity[0],
                        TaskDependency.successor_id == task_id,
                        TaskDependency.predecessor_id == predecessor_id,
                    )
                )
                if edge is None or (edge.run_id is not None and change.requires != edge.requires):
                    raise PlannerUnavailable("dependency_unavailable")
                pin = None
                if edge.run_id is not None:
                    pin = ResultPin(revision=edge.revision, run_id=edge.run_id, artifact_id=edge.artifact_id)
                change = DependencyChange(**{**change.model_dump(), "decision_id": edge.decision_id, "pin": pin})
        await dependency_service.apply(DependencyEdit(expected_versions=versions, changes=[change]), session=session)
