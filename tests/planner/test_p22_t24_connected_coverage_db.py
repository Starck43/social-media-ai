"""Connected correspondence records partial coverage and rejects missing admission scope."""

import json

import pytest

from app.api.v2 import tasks as api
from app.core.database import async_session_maker
from app.core.pii import decrypt_pii, encrypt_pii
from app.jobs.dispatcher import _execute_claimed
from app.models import WorkspaceConnection
from app.models.managers.job_manager import JobManager
from app.models.planner.task_run import TaskRun
from app.schemas.work_tasks import PlanPublication, WorkTaskCreate
from tests.jobs.test_p22_t03_execution_plan_db import _connection
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.mark.parametrize("missing_scope", [False, True], ids=["account-revoked", "scope-missing"])
async def test_connected_read_follows_pinned_account_scope(workspace, missing_scope):
    require_isolated_schema()
    connection_id, _ = await _connection(workspace)
    plan = {
        "steps": [
            {
                "name": "read",
                "operation": "messages.read_connected",
                "account_scope": "selected",
                "connection_ids": [connection_id],
            }
        ],
    }
    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="Synthetic connected correspondence"))
        await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        receipt = await api.run_task(task.id, "synthetic-connected")

    async with async_session_maker() as session, session.begin():
        run = await session.get(TaskRun, receipt.run_id)
        if missing_scope:
            snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
            del snapshot["correspondence_accounts"]
            run.admitted_inputs_encrypted = encrypt_pii(json.dumps(snapshot))
        else:
            connection = await session.get(WorkspaceConnection, connection_id)
            connection.is_active = False

    job = await JobManager.claim_job(receipt.job_id)
    assert job is not None
    outcome = await _execute_claimed(job)
    with workspace.scope():
        page = await api.list_runs(task.id, 50, None)
        current = page["items"][0]
        if missing_scope:
            assert outcome["status"] == "failed"
            assert current.result == {"code": "correspondence_scope_unavailable"}
        else:
            assert outcome["status"] == "done"
            assert current.result["coverage"] == "partial"
            result = await api.run_results(receipt.run_id)
            assert result["sources"] == []
            async with async_session_maker() as session:
                stored = await session.get(TaskRun, receipt.run_id)
                assert stored.result["steps"]["read"]["sources"] == [
                    {"connection_id": connection_id, "count": 0, "status": "unavailable"}
                ]
