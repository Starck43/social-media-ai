"""Rehearse the inverse transactionally on an empty activation table under the exclusive DB slot."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, select

from app.core.database import async_session_maker
from app.models.planner.task_run import TaskActivation
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_empty_activation_inverse_and_populated_refusal(workspace, vk_sources):
    schema = require_isolated_schema()
    (path,) = (Path(__file__).resolve().parents[2] / "migrations/current").glob("*p23t09_task_activation.py")
    spec = spec_from_file_location("activation_migration", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert schema == migration.S

    def rehearse(connection):
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert not inspect(connection).has_table("task_activations", schema=schema)
            migration.upgrade()
            assert inspect(connection).has_table("task_activations", schema=schema)
            connection.execute(
                TaskActivation.__table__.insert().values(
                    tenant_id=workspace.tenants[0].id,
                    task_id=task.id,
                    revision=ref.revision,
                    task_version=ref.task_version,
                    principal_id=workspace.user.id,
                    scheduled=True,
                    state="waiting",
                    reason="approval_pending",
                )
            )
            with pytest.raises(RuntimeError, match="task_activations_inverse_refused"):
                migration.downgrade()
            assert connection.scalar(select(TaskActivation.task_id)) == task.id

    with workspace.scope():
        async with async_session_maker() as session:
            task = await task_service.create(CreateTask(title="Reversal"), session=session)
            ref = await execution_plan_service.publish(
                task.id, task.version, _vk_collect(vk_sources[0]), session=session
            )
            await (await session.connection()).run_sync(rehearse)
            await session.rollback()
