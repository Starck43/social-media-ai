"""Offline shape of dormant generation storage, not a database behavior proof."""

from io import StringIO

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import Uuid, insert, inspect, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.core.config import settings
from app.models import UserCredential

__source_only__ = True

_COLUMN = "vk_search_generation"
_DIALECT = postgresql.dialect()


def test_generation_is_a_nullable_metadata_column_not_an_orm_attribute():
    table = UserCredential.__table__
    column = table.c[_COLUMN]
    assert isinstance(column.type, Uuid) and column.nullable
    assert column.default is None and column.server_default is None and column.onupdate is None
    assert list(table.c)[-1] is column
    assert _COLUMN not in inspect(UserCredential).attrs
    assert _COLUMN not in vars(UserCredential)
    ddl = str(CreateTable(table).compile(dialect=_DIALECT))
    assert f"{_COLUMN} UUID" in ddl


def test_ordinary_orm_sql_omits_the_generation():
    statements = (
        select(UserCredential),
        insert(UserCredential).values(
            user_id=1, platform="vk", kind="user_token", secret_encrypted="synthetic-fixture"
        ),
        update(UserCredential).where(UserCredential.id == 1).values(label="fixture"),
    )
    for statement in statements:
        assert _COLUMN not in str(statement.compile(dialect=_DIALECT))


def test_dormant_alembic_edge_emits_only_the_bounded_column_add():
    # Render the actual revision through Alembic and the PostgreSQL dialect.
    # No mock invocation/DDL forgery and no database execution on this lane.
    script = ScriptDirectory.from_config(Config("tests/fixtures/historical/alembic.ini"))
    revision = script.get_revision("0186")
    assert script.get_heads() == [revision.revision]
    assert revision.down_revision == "0185"
    output = StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output})
    with Operations.context(context):
        revision.module.upgrade()
    schema = _DIALECT.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    assert (
        output.getvalue().split()
        == (f"SET LOCAL lock_timeout = '2s'; ALTER TABLE {schema}.user_credentials ADD COLUMN {_COLUMN} UUID;").split()
    )
