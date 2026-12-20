"""Historical handoff from planner to schedule. Only the legacy Web fixture mounts it."""

from app.core.database import async_session_maker
from app.services.planner.legacy_migration import compatibility_writer
from app.services.planner.tasks import PlannerConflict, planner_service
from app.services.workspace.task_surface import REFERENCE_KEY, _positive, actor_identity
from app.types import ActionType
from tests.shared.legacy_task_creation import persist_task_create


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
