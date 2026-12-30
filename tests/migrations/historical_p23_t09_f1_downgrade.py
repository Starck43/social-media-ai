"""Explicit historical gate, outside pytest's default test_*.py discovery.

On a socket-only disposable p23t09f1 database, prepare a current Initial test_schema
for root conftest. Upgrade a separate empty historical_0160 schema to 0159
and then 0160 with tests/fixtures/historical/alembic.ini. Run this file by path.
"""

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from app.core.config import settings
from app.core.database import engine
from tests.support.schema_guard import require_isolated_schema


@pytest.fixture
def historical_connection(monkeypatch):
    if require_isolated_schema() != "test_schema":
        pytest.fail("Expected the disposable database's Initial test_schema")
    with engine.connect() as connection:
        if not connection.scalar(
            text(
                "SELECT current_database() = 'p23t09f1' AND inet_server_addr() IS NULL "
                "AND current_setting('listen_addresses') = ''"
            )
        ):
            pytest.fail("Requires the private socket-only p23t09f1 database")
        if connection.execute(text("SELECT version_num FROM historical_0160.alembic_version")).scalar_one() != "0160":
            pytest.fail("Prepare the historical graph at 0160 before running this test")
        monkeypatch.setattr(settings, "DB_SCHEMA", "historical_0160")
        require_isolated_schema()
        # Use the historical column contract, independent of current application models.
        # Closing this connection rolls back all fixture rows, even on failure.
        connection.exec_driver_sql(
            """
            INSERT INTO historical_0160.roles (id, codename) VALUES (1, 'user');
            INSERT INTO historical_0160.users (id, username, email, hashed_password, is_active, role_id)
            VALUES (1, 'owner', 'owner@example.invalid', 'synthetic', true, 1);
            INSERT INTO historical_0160.tenants (id, name, slug, plan_holder_user_id)
            VALUES (1, 'Test', 'test', 1);
            INSERT INTO historical_0160.tasks (
                id, tenant_id, owner_user_id, title_encrypted, series_template_encrypted, timezone, visibility,
                priority, status, category, tags, occurrence_key, occurrence_index, version
            ) VALUES (1, 1, 1, 'title', 'template', 'UTC', 'private', 'medium', 'todo', 'test', '[]', 'first', 0, 1);
            INSERT INTO historical_0160.task_plan_revisions (tenant_id, task_id, revision, definition_encrypted)
            VALUES (1, 1, 1, 'plan');
            """
        )
        yield connection


def _snapshot(connection):
    return (
        connection.execute(text("SELECT version_num FROM historical_0160.alembic_version")).scalar_one(),
        connection.execute(text("SELECT * FROM historical_0160.task_triggers ORDER BY id")).all(),
        connection.execute(text("SELECT * FROM historical_0160.task_runs ORDER BY id")).all(),
    )


@pytest.mark.parametrize("populated", ["trigger", "run"])
def test_migration_refuses_populated_downgrade(historical_connection, populated):
    connection = historical_connection
    if populated == "trigger":
        connection.execute(
            text(
                """INSERT INTO historical_0160.task_triggers (
                       id, tenant_id, task_id, revision, principal_id, cron_expression, timezone_name, enabled, next_due_at
                   ) VALUES (1, 1, 1, 1, 1, '* * * * *', 'UTC', true, now())"""
            )
        )
    else:
        connection.execute(
            text(
                """INSERT INTO historical_0160.task_runs (
                       id, tenant_id, task_id, revision, manual_actor_id, request_key, fingerprint, status,
                       effective_at, admitted_inputs_encrypted
                   ) VALUES (1, 1, 1, 1, 1, 'manual', 'fingerprint', 'pending', now(), 'inputs')"""
            )
        )
    before = _snapshot(connection)
    assert before[0] == "0160"
    assert (len(before[1]), len(before[2])) == ((1, 0) if populated == "trigger" else (0, 1))

    config = Config("tests/fixtures/historical/alembic.ini")
    config.attributes["connection"] = connection
    with pytest.raises(
        RuntimeError, match="Downgrade refused: canonical task runs or triggers contain durable records"
    ):
        command.downgrade(config, "0159")
    # Check before rollback so a partial destructive downgrade cannot be hidden.
    assert _snapshot(connection) == before
