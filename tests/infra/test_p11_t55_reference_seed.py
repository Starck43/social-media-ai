"""No-database regression for the canonical test reference seeding path."""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest
import sqlalchemy

from app.core.access_catalog import RESOURCES
from app.core.config import settings
from app.models import Base, ModelType, Permission
from app.types import ActionType
from scripts.setup_test_db import _seed_permissions

__source_only__ = True


class CatalogConnection:
    """Model the catalog boundary; exercise the real registration statements."""

    def __init__(self, partial):
        self.tables = {table.name for table in Base.metadata.tables.values() if table.schema == settings.DB_SCHEMA}
        assert "agent_tasks" not in self.tables
        self.resources = {}
        self.permissions = {}
        if partial:
            self.resources["scheduling.task"] = SimpleNamespace(id=701, resource_key="scheduling.task")
            self.permissions[701] = {ActionType.VIEW}

    def has_table(self, name, *, schema):
        assert schema == settings.DB_SCHEMA
        return name in self.tables

    def get_table_names(self, *, schema):
        assert schema == settings.DB_SCHEMA
        return self.tables

    def get_columns(self, name, *, schema):
        assert schema == settings.DB_SCHEMA
        table = {"model_types": ModelType.__table__, "permissions": Permission.__table__}[name]
        return [{"name": col.name} for col in table.columns]

    def execute(self, statement):
        params = statement.compile().params
        if statement.is_select:
            columns = list(statement.selected_columns)
            if columns[0].table is ModelType.__table__:
                if len(columns) == 1:
                    resource = self.resources.get(params["resource_key_1"])
                    return SimpleNamespace(scalar_one_or_none=lambda: resource.id if resource else None)
                return list(self.resources.values())
            assert columns[0].table is Permission.__table__
            model_id = params["model_type_id_1"]
            return SimpleNamespace(scalars=lambda: list(self.permissions.get(model_id, ())))
        assert statement.is_insert
        if statement.table.name == ModelType.__table__.name:
            key = params["resource_key"]
            assert key not in self.resources  # additive, not a duplicate or replacement
            identity = len(self.resources) + 100
            resource = next(item for item in RESOURCES if item.key == key)
            assert params["model_name"] == resource.model_name
            assert params["table_name"] == resource.table_name
            assert params["is_managed"] is True
            self.resources[key] = SimpleNamespace(id=identity, resource_key=key)
            return SimpleNamespace(scalar_one=lambda: identity)
        assert statement.table.name == Permission.__table__.name
        identity = params["model_type_id"]
        actions = self.permissions.setdefault(identity, set())
        action = ActionType[params["action_type"]]
        assert action not in actions
        actions.add(action)


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_reference_seed_restores_complete_catalog_without_legacy_table(monkeypatch, partial):
    conn = CatalogConnection(partial)
    monkeypatch.setattr("app.core.database.engine", SimpleNamespace(begin=lambda: nullcontext(conn)))
    monkeypatch.setattr(sqlalchemy, "inspect", lambda connection: conn if connection is conn else None)

    # This invokes the actual physical registrar, capability restoration and
    # permission writer, not mock substitutes for those functions.
    await _seed_permissions()
    actual = {
        key: {action.db_value for action in conn.permissions.get(row.id, ())} for key, row in conn.resources.items()
    }
    expected = {res.key: {action.db_value for action in res.actions} for res in RESOURCES}
    assert actual == expected
    assert actual["scheduling.task"] == {"configure", "create", "delete", "update", "view"}
    if partial:
        assert conn.resources["scheduling.task"].id == 701

    # Re-seeding leaves existing identities and actions intact.
    ids = {key: row.id for key, row in conn.resources.items()}
    await _seed_permissions()
    assert ids == {key: row.id for key, row in conn.resources.items()}
    assert actual == {
        key: {action.db_value for action in conn.permissions.get(row.id, ())} for key, row in conn.resources.items()
    }
