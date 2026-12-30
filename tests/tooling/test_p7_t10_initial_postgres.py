"""Opt-in real fresh-install contract; use an exclusive disposable cluster.

Run separately with --noconftest: root fixtures need an already bootstrapped
schema, while this case must observe the state before first_install. The
external runner owns cluster creation, owner preflight and complete disposal.
No reset, stamp, migration of existing data or owner-database mode is provided.
"""

import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _snapshot(connection):
    rows = {}
    sequences = {}
    from sqlalchemy import text

    for (table,) in connection.execute(
        text("SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname='public' ORDER BY tablename")
    ):
        assert re.fullmatch(r"[a-z_][a-z0-9_]*", table)
        values = connection.scalars(
            text(f'SELECT to_jsonb(t)::text FROM public."{table}" t ORDER BY to_jsonb(t)::text')
        ).all()
        rows[table] = (len(values), hashlib.sha256("\n".join(values).encode()).hexdigest())
    for (sequence,) in connection.execute(
        text("SELECT sequencename FROM pg_catalog.pg_sequences WHERE schemaname='public' ORDER BY sequencename")
    ):
        assert re.fullmatch(r"[a-z_][a-z0-9_]*", sequence)
        sequences[sequence] = tuple(
            connection.execute(text(f'SELECT last_value,is_called FROM public."{sequence}"')).one()
        )
    return rows, sequences


def test_real_initial_keeps_access_bootstrap_separate_and_repeat_preserves_it():
    if os.environ.get("P7T10_INITIAL_DRILL") != "1":
        pytest.skip("requires an explicitly provisioned private Initial fixture")

    from cryptography.fernet import Fernet
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.pool import NullPool

    raw_url = os.environ.get("P7T10_INITIAL_TEST_URL")
    raw_root = os.environ.get("P7T10_INITIAL_DRILL_ROOT")
    assert raw_url and raw_root, "Explicit disposable fixture URL and root required"
    root = Path(raw_root)
    assert root.is_absolute() and root == root.resolve() and not root.is_symlink()
    assert root.parent == Path("/tmp").resolve() and re.fullmatch(r"p7t10-[a-z0-9_-]+", root.name)
    for path in (root, root / "data", root / "socket"):
        info = path.stat()
        assert not path.is_symlink() and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700
    proof_path = root / "cluster-proof.json"
    info = proof_path.stat()
    assert not proof_path.is_symlink() and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o400
    proof = json.loads(proof_path.read_text())
    assert proof["data_directory"] == str(root / "data")
    assert re.fullmatch(r"p7t10_reference_[a-f0-9]{32}", proof["cluster_name"])
    target = make_url(raw_url)
    assert target.drivername == "postgresql+psycopg" and target.database == "p7t10_initial_contract"
    assert target.username and re.fullmatch(r"[a-z_][a-z0-9_]*", target.username)
    assert not target.password and not target.host and not target.port
    assert set(target.query) == {"host", "port"} and target.query["host"] == str(root / "socket")
    assert str(proof["port"]) == target.query["port"]
    assert not os.environ.get("PGSERVICE") and not os.environ.get("PGHOSTADDR")

    engine = create_engine(target, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            actual = connection.execute(
                text(
                    """
                SELECT pg_catalog.current_database(), pg_catalog.current_setting('cluster_name'),
                       pg_catalog.current_setting('port'),
                       extract(epoch FROM pg_catalog.pg_postmaster_start_time())::text,
                       pg_catalog.inet_server_addr() IS NULL,
                       pg_catalog.current_setting('listen_addresses') = '',
                       pg_catalog.current_setting('server_version_num')::integer / 10000 = 16
            """
                )
            ).one()
            assert tuple(actual) == (
                target.database,
                proof["cluster_name"],
                str(proof["port"]),
                proof["started_at"],
                True,
                True,
                True,
            )
            assert connection.execute(
                text(
                    """
                SELECT NOT rolsuper AND NOT rolbypassrls AND NOT rolreplication
                       AND NOT rolcreatedb AND NOT rolcreaterole
                FROM pg_catalog.pg_roles WHERE rolname=current_user
            """
                )
            ).scalar_one()
            assert (
                connection.execute(
                    text(
                        """
                SELECT count(*) FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public'
            """
                    )
                ).scalar_one()
                == 0
            )

        # The validated socket path contains no URL metacharacters. Keep its slashes
        # literal: the shared Alembic ConfigParser rejects percent interpolation.
        fixture_url = (
            f"postgresql+asyncpg://{target.username}@/{target.database}"
            f"?host={target.query['host']}&port={target.query['port']}"
        )
        env = {
            "PATH": os.defpath,
            "HOME": str(root),
            "PYTHONPATH": str(ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHON_DOTENV_DISABLED": "1",
            "SECRET_KEY": secrets.token_urlsafe(48),
            "PII_ENCRYPTION_KEYS": Fernet.generate_key().decode(),
            "PII_INDEX_KEY": secrets.token_hex(32),
            "DEBUG": "false",
            "LOG_LEVEL": "WARNING",
            "DB_POOL": "null",
            "DB_SCHEMA": "public",
            "DB_TEST_SCHEMA": "unused_working_schema",
            "POSTGRES_URL": fixture_url,
            "TEST_POSTGRES_URL": fixture_url,
            "SCHEDULER_ENABLED": "false",
            "USER_SERVICE_PLANS_ENABLED": "false",
        }
        for key in (
            "DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED",
            "NATIVE_MORNING_BRIEF_ENABLED",
            "BRIEF_WRITER_SELECTOR_ENABLED",
            "DIGEST_PROTECTED_HANDOFF_ENABLED",
            "BRIEF_PROTECTED_HANDOFF_ENABLED",
            "NATIVE_EFFECT_REHEARSAL_ENABLED",
        ):
            env[key] = "false"

        def run(*args):
            completed = subprocess.run(
                [sys.executable, "-B", *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120
            )
            assert completed.returncode == 0, completed.stdout + completed.stderr

        from scripts.ops.preflight_db_upgrade import release_chain

        upgrade = ("-m", "alembic", "upgrade", "head")
        # Replay the frozen base before validating the first release child.
        run("-m", "alembic", "upgrade", "baseline_0191")
        with engine.connect() as connection:
            baseline_rows, baseline_sequences = _snapshot(connection)
        run(*upgrade)
        with engine.connect() as connection:
            rows, sequences = _snapshot(connection)
            assert sequences == baseline_sequences
            assert {k: v for k, v in rows.items() if k != "alembic_version"} == {
                k: v for k, v in baseline_rows.items() if k != "alembic_version"
            }
            assert (
                connection.execute(
                    text(
                        """
                SELECT column_name, is_nullable
                FROM information_schema.columns
                WHERE table_schema='public' AND table_name='task_notes'
                  AND column_name IN ('reply_to_id', 'updated_at')
                ORDER BY column_name
            """
                    )
                ).all()
                == [("reply_to_id", "YES"), ("updated_at", "YES")]
            )
            assert (
                connection.scalar(
                    text(
                        """
                SELECT confdeltype FROM pg_catalog.pg_constraint
                WHERE conrelid='public.task_notes'::regclass
                  AND conname='fk_task_notes_reply_to'
            """
                    )
                )
                == "n"
            )
            assert {name: count for name, (count, _digest) in rows.items() if count} == {
                "alembic_version": 1,
                "platforms": 2,
                "scenario_templates": 13,
            }
            assert connection.scalars(text("SELECT version_num FROM public.alembic_version")).all() == [
                release_chain()[-1]
            ]
            reference = json.loads((ROOT / "migrations/current/baseline_0191_reference.json").read_text())
            for table, key in (("platforms", "platform_type"), ("scenario_templates", "slug")):
                stored = connection.scalars(text(f'SELECT to_jsonb(t) FROM public."{table}" t')).all()
                by_key = {row[key]: row for row in stored}
                assert set(by_key) == {row[key] for row in reference[table]}
                for expected in reference[table]:
                    assert {field: by_key[expected[key]][field] for field in expected} == expected

        # Supply only the interactive input boundary. Account/grant logic is unchanged.
        run(
            "-c",
            """
import asyncio, secrets
from scripts.setup import first_install
from app.core.database import async_engine, engine
first_install._owner_input = lambda: (
    'p7_initial_contract', 'p7initial@example.invalid', 'P7 Initial Contract', 'Synthetic-' + secrets.token_hex(16)
)
async def main():
    try:
        await first_install.initialize_first_install()
    finally:
        await async_engine.dispose()
        engine.dispose()
asyncio.run(main())
""",
        )
        with engine.connect() as connection:
            before = _snapshot(connection)
            rows = before[0]
            assert rows["model_types"][0] > 0 and rows["permissions"][0] > 0
            assert rows["role_permission"][0] > 0 and rows["workspace_role_permission"][0] > 0
            assert rows["users"][0] == rows["tenants"][0] == rows["tenant_users"][0] == 1
            assert (
                connection.execute(
                    text(
                        """
                SELECT count(*) FROM public.users u JOIN public.roles r ON r.id=u.role_id
                WHERE u.username='p7_initial_contract' AND u.is_active AND r.codename='superuser'
            """
                    )
                ).scalar_one()
                == 1
            )
        run(*upgrade)
        with engine.connect() as connection:
            assert _snapshot(connection) == before
    finally:
        engine.dispose()
