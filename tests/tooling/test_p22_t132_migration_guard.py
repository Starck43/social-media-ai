"""The private dashboard revision must preserve an incomplete access catalog."""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.config import Config
from alembic.runtime.migration import MigrationInfo
from alembic.script import ScriptDirectory

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("upgrade", [True, False])
def test_0188_leaves_existing_catalog_absence_unchanged(monkeypatch, upgrade):
    from scripts.migrations import register_model_types

    c = Config(str(ROOT / "tests/fixtures/historical/alembic.ini"))
    s = ScriptDirectory.from_config(c)
    revision = s.get_revision("0188")
    assert revision.down_revision == "0187"
    # Load only the real callback, not Alembic's top-level engine setup. The
    # reconciliation spy restores a deliberately absent pre-existing resource.
    path = ROOT / "tests/fixtures/historical/env.py"
    hook = next(
        node
        for node in ast.parse(path.read_text()).body
        if isinstance(node, ast.FunctionDef) and node.name == "on_version_apply"
    )
    definition = ast.Module(body=[ast.parse("from __future__ import annotations").body[0], hook], type_ignores=[])
    scope = {"config": c}
    exec(compile(definition, str(path), "exec"), scope)
    missing_resource = "analysis.result"
    catalog = {"tasks.task": {"view"}}
    calls = []

    def reconcile(connection, is_upgrade):
        calls.append(is_upgrade)
        connection[missing_resource] = {"view"}

    monkeypatch.setattr(register_model_types, "register_model_types", reconcile)
    context = SimpleNamespace(connection=catalog, get_current_revision=lambda: revision.revision)
    # For both directions Alembic names the edge after its upper revision.
    step = MigrationInfo(s.revision_map, upgrade, False, revision.revision, revision.down_revision)
    scope["on_version_apply"](context, step, (), {})
    assert calls == [] and catalog == {"tasks.task": {"view"}}
