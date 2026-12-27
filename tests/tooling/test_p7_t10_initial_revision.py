"""P7-T10 fresh-only initial graph and immutable artifact checks."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from migrations.current import baseline_0191

ROOT = Path(__file__).resolve().parents[2]


def test_default_and_initial_use_one_release_graph():
    path = str(ROOT / "alembic.ini")
    default = ScriptDirectory.from_config(Config(path))
    initial = ScriptDirectory.from_config(Config(path, ini_section="initial"))
    from scripts.ops.preflight_db_upgrade import release_chain

    assert default.get_bases() == initial.get_bases() == ["baseline_0191"]
    assert default.get_heads() == initial.get_heads() == [release_chain()[-1]]


def test_task_note_threads_is_first_numbered_release_revision():
    path = str(ROOT / "alembic.ini")
    for section in ("alembic", "initial"):
        graph = ScriptDirectory.from_config(Config(path, ini_section=section))
        revision = graph.get_revision("0001")
        assert revision.down_revision == "baseline_0191"
        assert graph.get_revision("baseline_0191").nextrev == frozenset({"0001"})
        assert "i_p22t160_note_threads" not in {item.revision for item in graph.walk_revisions()}


def test_exact_artifact_uses_local_settings_and_does_not_own_marker():
    snapshot = baseline_0191._SQL_PATH.read_bytes()
    rendered = baseline_0191._render_sql(snapshot)
    assert "CREATE TABLE public.alembic_version" not in rendered
    assert "alembic_version_pkc PRIMARY KEY" not in rendered
    assert "CREATE TABLE public.task_notes" in rendered
    assert "SET check_function_bodies = false;" not in rendered
    assert "SET LOCAL check_function_bodies = false;" in rendered
    assert "set_config('search_path', '', true)" in rendered
    assert "SET LOCAL default_table_access_method = heap;" in rendered
    assert "SET statement_timeout = 0;" not in rendered
    with pytest.raises(ValueError, match="does not match"):
        baseline_0191._render_sql(snapshot + b"\n")


class FakeConnection:
    dialect = SimpleNamespace(name="postgresql", driver="psycopg")

    def __init__(self, replies, *, transaction=True):
        self.replies = iter(replies)
        self.statements = []
        self.transaction = transaction

    def in_transaction(self):
        return self.transaction

    def execute(self, statement, params=None):
        self.statements.append((str(statement), params))
        return SimpleNamespace(scalar_one=lambda: next(self.replies))


@pytest.mark.parametrize(
    ("replies", "message", "checks"),
    [
        ([False], "holds the database lock", 1),
        ([True, False], "new empty", 2),
        ([True, True, True], "cannot adopt", 3),
    ],
)
def test_guard_refuses_before_touching_ddl(replies, message, checks):
    conn = FakeConnection(replies)
    with pytest.raises(RuntimeError, match=message):
        baseline_0191._install(conn, "public")
    assert len(conn.statements) == checks
    assert all(sql.strip().startswith("SELECT") for sql, _ in conn.statements)


def test_nonpublic_or_no_transaction_refused_before_database_read():
    conn = FakeConnection([], transaction=False)
    with pytest.raises(RuntimeError, match="DB_SCHEMA=public"):
        baseline_0191._clean_target(conn, "test_schema")
    with pytest.raises(RuntimeError, match="one Alembic transaction"):
        baseline_0191._clean_target(conn, "public")
    assert not conn.statements


def test_reference_data_uses_ordinary_inserts_into_new_tables():
    conn = FakeConnection([])
    baseline_0191._seed_reference(conn)
    assert len(conn.statements) == 2
    (platform_sql, platforms), (template_sql, templates) = conn.statements
    assert platform_sql.startswith("INSERT INTO public.platforms ")
    assert template_sql.startswith("INSERT INTO public.scenario_templates ")
    assert {(row["platform_type"], row["base_url"]) for row in platforms} == {
        ("vk", "https://vk.com"),
        ("telegram", "https://t.me"),
    }
    assert all(set(row) == {"platform_type", "name", "base_url", "is_active"} for row in platforms)
    assert all(row["is_active"] is True for row in platforms + templates)
    assert len(templates) == len({row["slug"] for row in templates}) == 13
    assert all("id" not in row and "seeded_by" not in row["scope"] for row in templates)
    assert len([row for row in templates if "focus_options" in row["scope"]]) == 3


def test_downgrade_refuses_without_doing_work():
    with pytest.raises(RuntimeError, match="irreversible"):
        baseline_0191.downgrade()
