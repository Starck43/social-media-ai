"""Real SQLAlchemy PostgreSQL dialect quoting; no app, network or database."""

import importlib.util
import sys
from pathlib import Path

import pytest
from sqlalchemy.dialects import postgresql

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("scripts.schema_guards", ROOT / "scripts/schema_guards.py")
GUARDS = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = GUARDS
SPEC.loader.exec_module(GUARDS)


@pytest.mark.parametrize(
    ("schema", "expected_schema"),
    [("t12_drill", "t12_drill"), ("MixedCase", '"MixedCase"'), ("select", '"select"')],
)
def test_0181_brief_writer_bootstrap_body_uses_alembic_schema_quoting(schema, expected_schema):
    # Use the real PostgreSQL preparer; only table introspection and execution are doubles.
    statements = []

    class Dialect(postgresql.dialect):
        def get_table_names(self, _conn, schema):
            return ["tenants", "morning_brief_writers"]

    class Connection:
        dialect = Dialect()

        def execute(self, statement):
            statements.append(statement)

    GUARDS.apply_schema_guards(Connection(), schema, lambda statement: statement)

    prefix = f'CREATE OR REPLACE FUNCTION "{schema}"."protect_brief_writer_history"() '
    writer_guard = next(statement for statement in statements if statement.startswith(prefix))
    assert f"FROM {expected_schema}.tenants WHERE id = OLD.tenant_id" in writer_guard
