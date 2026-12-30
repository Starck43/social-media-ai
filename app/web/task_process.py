"""Read-only presentation of the connected component authorized by T05."""

from graphlib import TopologicalSorter

from sqlalchemy import select

from app.core.database import async_session_maker
from app.models.planner import Task, TaskDependency
from app.services.planner.canonical_tasks import task_service
from app.services.planner.dependencies import dependency_service
from app.types import ActionType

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


async def process_layout(task_id: int) -> dict:
    """Discover successors by ID only. Follow an edge only when inspect exposes it."""
    reports = {}
    parents = {}

    async with async_session_maker() as session:
        identity = await task_service.action_actor(session, ActionType.VIEW)
        tenant, actor, role = identity
        await task_service._task(session, task_id, identity)
        remaining = MAX_REQUIREMENTS

        async def inspect(node_id):
            nonlocal remaining
            if node_id not in reports:
                if len(reports) >= MAX_INSPECTIONS:
                    raise ProcessUnavailable
                # Inspect resolves every incoming edge. Bound that work before
                # reading any pins while the shared planner lock is held.
                incoming = await session.scalars(
                    select(TaskDependency.id)
                    .where(TaskDependency.tenant_id == tenant, TaskDependency.successor_id == node_id)
                    .limit(remaining + 1)
                )
                remaining -= len(incoming.all())
                if remaining < 0:
                    raise ProcessUnavailable
                report = await dependency_service.inspect(node_id, session=session)
                reports[node_id] = report
                parents[node_id] = {r.predecessor_id for r in report.requirements if r.predecessor_id is not None}
            return parents[node_id]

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
                    Task.tenant_id == tenant,
                    task_service.visibility(actor, role),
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

        tasks = {
            row.id: row
            for row in await session.execute(
                select(Task.id, Task.title_encrypted.label("title"), Task.version).where(
                    Task.tenant_id == tenant, Task.id.in_(component), task_service.visibility(actor, role)
                )
            )
        }

    graph = TopologicalSorter({node_id: parents[node_id] for node_id in component})
    graph.prepare()
    stages = []
    while graph.is_active():
        ready = sorted(graph.get_ready())
        stages.append(ready)
        graph.done(*ready)
    return {
        "task_id": task_id,
        "stages": stages,
        "tasks": tasks,
        "reports": {node_id: reports[node_id] for node_id in component},
        "conditions": CONDITIONS,
    }
