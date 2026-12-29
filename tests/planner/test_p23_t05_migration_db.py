"""P23-T05 migration rehearsal on a disposable database already upgraded to the candidate."""

import os
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, select

from app.core.database import async_session_maker
from app.models.planner import TaskDependency, TaskLink
from app.services.planner.canonical_tasks import CreateTask, task_service
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [
    pytest.mark.tenancy,
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv("P23_T05_DISPOSABLE_DB") != "1", reason="requires a disposable database"),
]


async def test_empty_inverse_existing_links_and_populated_refusal(workspace):
    schema = require_isolated_schema()
    root = Path(__file__).resolve().parents[2]
    (path,) = (root / "migrations/current").glob("*p23t05_task_dependencies.py")
    spec = spec_from_file_location("dependency_migration", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.S == schema

    def rehearse(connection):
        def links():
            return connection.execute(
                select(TaskLink.__table__).where(TaskLink.tenant_id == tenant).order_by(TaskLink.relation)
            ).all()

        original = links()
        assert [row.relation for row in original] == ["execution_for", "related"]
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert not inspect(connection).has_table("task_dependencies", schema=schema)
            assert links() == original
            migration.upgrade()
            assert inspect(connection).has_table("task_dependencies", schema=schema)
            assert links() == original
            connection.execute(
                TaskDependency.__table__.insert().values(
                    tenant_id=tenant, predecessor_id=first.id, successor_id=second.id, requires="success"
                )
            )
            with pytest.raises(RuntimeError, match="task_dependencies_inverse_refused"):
                migration.downgrade()
            assert connection.scalar(select(TaskDependency.predecessor_id)) == first.id
            assert links() == original

    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as session:
            first = await task_service.create(CreateTask(title="Parent"), session=session)
            second = await task_service.create(CreateTask(title="Child", parent_id=first.id), session=session)
            for relation in ("execution_for", "related"):
                session.add(TaskLink(tenant_id=tenant, from_task_id=first.id, to_task_id=second.id, relation=relation))
            await session.flush()
            await (await session.connection()).run_sync(rehearse)
            await session.rollback()
