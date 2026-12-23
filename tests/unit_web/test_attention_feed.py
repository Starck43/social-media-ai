"""Source-only checks for the bell shell and credential metadata.

Personal receipt authorization is covered by the notification database tests.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_notification_controller_partial_snapshot_contracts():
    result = subprocess.run(
        ["node", "tests/js/web_shell_state.cjs"], cwd=ROOT, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_template_unifies_connection_area_and_never_links_raw_remote_destinations():
    base = (ROOT / "app/web/templates/web/base.html").read_text()
    template = (ROOT / "app/web/templates/web/_shell_notifications.html").read_text()
    assert "Подключения требуют внимания" not in base
    assert 'include "web/_shell_notifications.html"' in base
    assert 'x-show="n.read_id"' in template and ':key="n.key"' in template
    assert 'x-text="n.message"' in template and "x-html" not in template


def isolated_function(path, name, scope):
    tree = ast.parse((ROOT / path).read_text())
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
    node.body = [n for n in node.body if not isinstance(n, ast.ImportFrom)]
    exec(
        compile(
            ast.fix_missing_locations(
                ast.Module(
                    body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), node],
                    type_ignores=[],
                )
            ),
            "isolated metadata lookup",
            "exec",
        ),
        scope,
    )
    return scope[name]


@pytest.mark.asyncio
async def test_personal_status_metadata_query_selects_only_status_columns_and_one_latest_row():
    calls = []

    class Column:
        def __init__(self, name):
            self.name = name

        def desc(self):
            return self

    model = SimpleNamespace(**{n: Column(n) for n in ("updated_at", "created_at", "id", "expires_at", "meta")})

    class Query:
        def filter(self, **kwargs):
            calls.append(("filter", kwargs))
            return self

        def order_by(self, *clauses):
            calls.append(("order", [n.name for n in clauses]))
            return self

        def values(self, *columns):
            calls.append(("columns", [n.name for n in columns]))
            return self

        async def first_row(self):
            calls.append(("one-row",))
            return SimpleNamespace(meta={}, expires_at=None)

    scope = dict(UserCredential=model, func=SimpleNamespace(coalesce=lambda *args: Column("coalesced_time")))
    function = isolated_function("app/models/managers/user_credential_manager.py", "newest_status_metadata", scope)
    await function(Query(), user_id=101, platform="vk", kind="user_token")
    assert calls == [
        ("filter", {"user_id": 101, "platform": "vk", "kind": "user_token", "is_active": True}),
        ("order", ["coalesced_time", "id"]),
        ("columns", ["expires_at", "meta", "created_at", "updated_at"]),
        ("one-row",),
    ]
    # Pin the real manager API's one-row cap, without loading the ORM/app.
    tree = ast.parse((ROOT / "app/models/managers/base_manager.py").read_text())
    first = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "first_row")
    assert any(
        isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "limit"
        and isinstance(n.args[0], ast.Constant)
        and n.args[0].value == 1
        for n in ast.walk(first)
    )


@pytest.mark.asyncio
async def test_canonical_connection_status_uses_bounded_caller_metadata_not_secret_or_bulk_vault_reads():
    calls = []

    async def metadata(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(meta={}, expires_at=None)

    scope = {"user_credentials": SimpleNamespace(newest_status_metadata=metadata)}
    function = isolated_function("app/services/social/connections.py", "_vault_row", scope)
    assert await function(None, "vk", "user_token") is None
    assert calls == []
    await function(101, "vk", "user_token")
    assert calls == [{"user_id": 101, "platform": "vk", "kind": "user_token"}]
