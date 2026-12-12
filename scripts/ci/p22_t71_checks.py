"""Run the P22-T71 focused checks on an owned ephemeral PostgreSQL schema.

Usage: .venv/bin/python scripts/ci/p22_t71_checks.py <expected-SHA> <pytest paths...>
Only localhost/social_manager is permitted. The schema must not exist; its
layout is inventoried around pytest and it is dropped even if pytest fails.
This metadata/guard bootstrap tests ORM integration, not migration deployment.
"""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def main():
    import psycopg2
    from dotenv import load_dotenv
    from psycopg2 import sql

    from scripts.ci.schema_inventory import diff, libpq_dsn, snapshot

    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if actual != sys.argv[1]:
        raise SystemExit("candidate_sha_mismatch")
    load_dotenv(ROOT / ".env", override=False)
    main_root = subprocess.check_output(["git", "worktree", "list", "--porcelain"], cwd=ROOT, text=True)
    load_dotenv(Path(main_root.splitlines()[0].removeprefix("worktree ")) / ".env", override=False)
    url = os.environ.get("TEST_POSTGRES_URL") or os.environ.get("POSTGRES_URL", "")
    target = urlparse(url)
    if target.hostname not in {"localhost", "127.0.0.1"} or target.path != "/social_manager":
        raise SystemExit("only_local_social_manager_authorized")
    schema = "p22_t71_" + actual[:12]
    os.environ["DB_TEST_SCHEMA"] = schema
    os.environ["DEBUG"] = "false"
    # The helper and subprocess share the original working schema so conftest
    # can prove it is different from the owned test target.
    working_schema = os.environ.get("DB_SCHEMA", "public")
    with psycopg2.connect(libpq_dsn(url)) as lock:
        lock.autocommit = True
        with lock.cursor() as cur:
            cur.execute("select pg_try_advisory_lock(hashtext(%s))", (schema,))
            if not cur.fetchone()[0]:
                raise SystemExit("schema_owned_by_another_runner")
            cur.execute("select 1 from pg_namespace where nspname=%s", (schema,))
            if cur.fetchone():
                raise SystemExit("schema_already_exists_preserve_for_owner")
            before = snapshot(schema)
            code = 1
            try:
                from scripts.setup_test_db import database_name, ensure_test_database, resolve_and_redirect

                working_url, test_url, _ = resolve_and_redirect()
                from alembic.config import Config
                from alembic.script import ScriptDirectory

                from app.core.database import async_engine

                heads = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini"))).get_heads()
                print(f"CANDIDATE={actual} DB=localhost/social_manager SCHEMA={schema} HEADS={heads}", flush=True)

                async def setup():
                    await ensure_test_database(
                        test_url, shares_working_database=database_name(working_url) == database_name(test_url)
                    )
                    await async_engine.dispose()

                asyncio.run(setup())
                layout = snapshot(schema)
                env = {**os.environ, "DB_SCHEMA": working_schema}
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "pytest",
                        "-p",
                        "no:cacheprovider",
                        "-o",
                        "addopts=",
                        "-q",
                        "--tb=short",
                        *sys.argv[2:],
                    ],
                    cwd=ROOT,
                    env=env,
                )
                code = result.returncode
                changes = diff(layout, snapshot(schema))
                print(f"SCHEMA_DIFF={changes}", flush=True)
                if changes:
                    code = 1
            finally:
                cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
                lock.commit()  # A connection context starts a transaction even in autocommit mode.
                leftovers = diff(before, snapshot(schema))
                print(f"CLEANUP_DIFF={leftovers}", flush=True)
                if leftovers:
                    code = 1
            return code


if __name__ == "__main__":
    raise SystemExit(main())
