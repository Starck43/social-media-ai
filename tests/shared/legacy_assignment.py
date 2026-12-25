"""Pre-retirement planner assignments and result handoffs for historical tests only."""

from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.permissions import get_current_user, has_permission
from app.core.tenant_context import current_tenant_id
from app.models import Job
from app.services.planner.contracts import TaskCreate, TaskUpdate
from app.services.planner.legacy_migration import compatibility_writer
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable, planner_service
from app.services.task_contracts import agent_task_url
from app.services.workspace.task_surface import _positive, actor_identity, quick_origin
from app.types import ActionType
from tests.shared.legacy_schedules import AgentTask
from tests.shared.legacy_task_creation import persist_task_create

REFERENCE_KEY = "planner_reference"


async def create_linked_assignment(*, task_values, source_ids, tenant_id, planner_id, expected_version):
    if not _positive(planner_id) or not _positive(expected_version):
        raise ValueError("invalid_planner_reference")
    async with async_session_maker() as session, session.begin():
        # Own the workspace write lock before source admission/task locks.
        identity = await actor_identity(session, "plannertask", write_lock=True)
        await actor_identity(session, "agenttask", ActionType.CREATE)
        task = await planner_service._task(session, planner_id, identity, lock=True)
        if tenant_id != identity[0] or task.version != expected_version:
            raise PlannerConflict("planner_changed")
        canonical_planner = await compatibility_writer.planner(session, task)
        payload = dict(task_values.get("payload") or {})
        payload[REFERENCE_KEY] = {"tenant_id": identity[0], "task_id": task.id}
        return await persist_task_create(
            session,
            task_values={**task_values, "payload": payload},
            source_ids=source_ids,
            tenant_id=tenant_id,
            canonical_owner_id=identity[1],
            attach_to_task_id=canonical_planner.id,
        )


async def quick_create(title, description="", *, origin=None, origin_id=None, boundary="cloud", thread_id=None):
    async with async_session_maker() as session, session.begin():
        # Lock planner first, then inspect the referenced source in the same UoW.
        await planner_service._actor(session, ActionType.CREATE)
        reference = await quick_origin(
            origin=origin, origin_id=origin_id, boundary=boundary, thread_id=thread_id, session=session
        )
        if reference:
            description = f"{description}\n\n{reference['href']}".strip()
        return await planner_service.create(TaskCreate(title=title, description=description), session=session)


async def linked_planner(agent):
    """Resolve a reference under current visibility; never show stale task text."""
    reference = (agent.payload or {}).get(REFERENCE_KEY)
    if reference is None:
        return None
    if (
        not isinstance(reference, dict)
        or reference.get("tenant_id") != current_tenant_id()
        or agent.tenant_id != current_tenant_id()
        or not _positive(reference.get("task_id"))
        or not has_permission(get_current_user(), "plannertask", ActionType.VIEW)
    ):
        return {"status": "unavailable"}
    try:
        task = await planner_service.get(reference["task_id"])
    except (LookupError, ValueError, PermissionError):
        return {"status": "unavailable"}
    return {"status": "available", "task": task}


async def _result(session, agent_id, job_id, *, write=False):
    if not _positive(agent_id) or not _positive(job_id):
        raise PlannerUnavailable("result_unavailable")
    # Planner write lock first prevents a read->write workspace lock upgrade.
    identity = await planner_service._actor(session, ActionType.UPDATE if write else ActionType.VIEW)
    await actor_identity(session, "agenttask")
    await actor_identity(session, "job")
    agent = await session.scalar(
        select(AgentTask).where(AgentTask.tenant_id == identity[0], AgentTask.id == agent_id).with_for_update(read=True)
    )
    job = await session.scalar(
        select(Job)
        .where(Job.tenant_id == identity[0], Job.id == job_id, Job.agent_task_id == agent_id, Job.status == "done")
        .with_for_update(read=True)
    )
    reference = (agent.payload or {}).get(REFERENCE_KEY) if agent is not None else None
    if (
        job is None
        or not isinstance(reference, dict)
        or reference.get("tenant_id") != identity[0]
        or not _positive(reference.get("task_id"))
    ):
        raise PlannerUnavailable("result_unavailable")
    task = await planner_service._task(session, reference["task_id"], identity, lock=write)
    return await planner_service.get(task.id, session=session)


async def result_preview(agent_id, job_id):
    async with async_session_maker() as session, session.begin():
        task = await _result(session, agent_id, job_id)
        return {"task": task, "agent_id": agent_id, "job_id": job_id}


async def apply_result(agent_id, job_id, expected_version, *, operation, annotation=""):
    if operation not in {"annotate", "complete"} or not _positive(expected_version):
        raise ValueError("invalid_result_decision")
    async with async_session_maker() as session, session.begin():
        task = await _result(session, agent_id, job_id, write=True)
        if task.version != expected_version or task.status in {"done", "cancelled"}:
            raise PlannerConflict("planner_changed")
        if operation == "complete":
            return (await planner_service.complete(task.id, expected_version, session=session)).task
        note = annotation.strip()
        if not note:
            raise ValueError("annotation_required")
        description = f"{task.description}\n\n{note}\n{agent_task_url(agent_id)} (Job #{job_id})".strip()
        return await planner_service.update(
            task.id,
            TaskUpdate(expected_version=expected_version, scope="occurrence", description=description),
            session=session,
        )
