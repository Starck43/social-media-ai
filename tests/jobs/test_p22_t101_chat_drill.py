"""Canonical chat and run identity across a reversible private storage rehearsal."""

import pytest

from app.core.config import settings
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_chat import task_chat_service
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
        other = await task_service.create(CreateTask(title="Separate conversation"))
        before = await task_chat_service.list_task_conversations()
        assert {row["task_id"] for row in before} == {task.id, other.id}
        assert not any(row["saved"] for row in before)
        assert _conversation_task_id(f"task:{task.id}") == task.id
        assert _conversation_task_id(str(task.id)) is None
        assert _conversation_task_id(f"agent_task:{task.id}") is None

    async with without_schedules(seal=True):
        with workspace.scope():
            assert await task_chat_service.list_task_conversations() == before
            run = await task_run_service.admit_manual(
                task.id, expected_revision=reference.revision, request_key="chat-drill"
            )
            cards = await task_cards_by_ids([task.id, other.id])
            assert cards[task.id]["active_run"]["id"] == run.run_id
            assert cards[other.id]["latest_run"] is None
            with pytest.raises(TaskRunAdmissionError, match="run_unavailable"):
                await task_run_service.cancel_run(other.id, run.run_id)

        with workspace.scope(1):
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
        card = (await task_cards_by_ids([task.id]))[task.id]
        assert card["active_run"] is None
        assert card["latest_run"]["run_id"] == run.run_id
        assert card["latest_run"]["status"] == "cancelled"
