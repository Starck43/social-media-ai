"""Canonical chat and run identity across a reversible private storage rehearsal."""

import pytest

from app.core.config import settings
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_chat import TaskChatDenied, task_chat_service
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
from app.services.workspace.task_hub import task_cards_by_ids
from app.web.chat import _conversation_task_id
from tests.jobs.test_p22_t04_run_admission_db import _publish
from tests.shared.maintenance_storage import without_schedules

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_chat_and_run_identity_survive_schedule_removal(workspace):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires the private socket-only T85 cluster")
    task, reference, _ = await _publish(workspace)
    with workspace.scope():
        other = await task_service.create(CreateTask(title="Separate 100%_conversation"))
        before = await task_chat_service.list_task_conversations()
        assert {row["task_id"] for row in before} == {task.id, other.id}
        assert not any(row["saved"] for row in before)
        assert _conversation_task_id(f"task:{task.id}") == task.id
        for stale in (str(task.id), f"agent_task:{task.id}"):
            with pytest.raises(TaskChatDenied):
                _conversation_task_id(stale)

    async with without_schedules(seal=True):
        with workspace.scope():
            assert await task_chat_service.list_task_conversations() == before
            user = workspace.user.id
            page, more = await task_chat_service.picker_page(user, search="100%_", offset=0, limit=1)
            assert page == [{"id": f"task:{other.id}", "name": other.title}] and more
            assert await task_chat_service.picker_page(user, search="%", offset=1, limit=1) == ([], False)
            with pytest.raises(PermissionError):
                await task_chat_service.picker_page(workspace.other_user.id, search="", offset=0, limit=20)
            run = await task_run_service.admit_manual(
                task.id, expected_revision=reference.revision, request_key="chat-drill"
            )
            assert await task_chat_service.recent_runs(user) == [
                {
                    "id": f"run:{run.run_id}",
                    "name": task.title,
                    "status": "pending",
                    "task_url": f"/web/tasks/{task.id}",
                }
            ]
            cards = await task_cards_by_ids([task.id, other.id])
            assert cards[task.id]["active_run"]["id"] == run.run_id
            assert cards[other.id]["latest_run"] is None
            with pytest.raises(TaskRunAdmissionError, match="run_unavailable"):
                await task_run_service.cancel_run(other.id, run.run_id)

        with workspace.scope(1):
            assert await task_chat_service.recent_runs(user) == []
            assert await task_chat_service.picker_page(user, search="", offset=0, limit=20) == ([], False)
            assert await task_chat_service.list_task_conversations() == []
            assert not (await task_chat_service.open_task_chat(task.id)).available
            assert await task_cards_by_ids([task.id]) == {}
            with pytest.raises(PlannerUnavailable):
                await task_run_service.cancel_run(task.id, run.run_id)

        with workspace.scope():
            assert (await task_run_service.get_receipt(run.run_id)).status == "pending"
            cancelled = await task_run_service.cancel_run(task.id, run.run_id)
            assert cancelled.status == "cancelled"

    with workspace.scope():
        assert await task_chat_service.list_task_conversations() == before
        assert await task_run_service.get_receipt(run.run_id) == cancelled
        assert (await task_chat_service.recent_runs(user))[0]["status"] == "cancelled"
        card = (await task_cards_by_ids([task.id]))[task.id]
        assert card["active_run"] is None
        assert card["latest_run"]["run_id"] == run.run_id
        assert card["latest_run"]["status"] == "cancelled"
