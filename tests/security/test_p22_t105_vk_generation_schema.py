"""Offline shape of dormant generation storage, not a database behavior proof."""

from sqlalchemy import Uuid, inspect, insert, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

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
