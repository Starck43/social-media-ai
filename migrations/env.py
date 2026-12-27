import os
import re
import sys
from pathlib import Path
from typing import Any, Collection, Iterable, Mapping

from alembic import context
from alembic.operations import MigrationScript
from alembic.runtime.migration import MigrationContext, MigrationInfo
from dotenv import load_dotenv
from sqlalchemy import engine_from_config

project_root = str(Path(__file__).resolve().parent.parent)
sys.path.append(project_root)

load_dotenv(os.path.join(project_root, ".env"))

try:
    from app.core.config import settings
    from app.core.database import sync_database_url
    from app.models import Base

except ImportError as e:
    print(f"Error importing modules: {e}")
    raise

# Set the target metadata for autogenerate support
target_metadata = Base.metadata
config = context.config

# Configure migration settings
# `Settings.POSTGRES_URL` names asyncpg (the API's driver). Alembic builds a
# synchronous engine, so it must use the psycopg form or the first connection
# raises `MissingGreenlet` before any revision runs.
config.set_main_option("sqlalchemy.url", sync_database_url(settings.POSTGRES_URL))
config.set_main_option("version_path_separator", "_")


def include_object(_, __, type_, reflected, compare_to):
    """Don’t generate any DROP TABLE directives with autogenerate."""

    if type_ == "table" and reflected and compare_to is None:
        return False
    else:
        return True


def process_revision_directives(
    ctx: MigrationContext,
    revision: str | Iterable[str | None] | Iterable[str],
    directives: list[MigrationScript],
):
    """
    A function that will be passed a structure representing the result of
    an autogenerate or plain “revision” operation.
    """
    script = directives[0]

    from alembic.script import ScriptDirectory

    script_dir = ScriptDirectory.from_config(config)

    revs = []

    for rev in script_dir.walk_revisions():
        if rev and rev.revision and rev.revision.isdigit():
            revs.append(int(rev.revision))
        elif rev and rev.revision:
            match = re.fullmatch(r"baseline_(\d+)", rev.revision)
            if match:
                revs.append(int(match.group(1)))

    script.rev_id = "0001" if not revs else f"{max(revs) + 1:04d}"


def on_version_apply(
    ctx: MigrationContext, step: MigrationInfo, heads: Collection[Any], run_args: Mapping[str, Any]
) -> None:
    """Handle model type registration after migrations."""
    if step.is_stamp and config.attributes.get("skip_model_type_registration_on_stamp"):
        return
    # Internal comparison storage is not a catalog reconciliation. up_revision_id
    # identifies the F2 edge in either direction.
    if step.is_migration and step.up_revision_id == "0184":
        return
    # 0119 owns its catalog rows; the configuration/secret-only revisions
    # below deliberately add no generic resources or secret CRUD grants.
    # Do not run the generic
    # post-migration reconciler after either upgrade or downgrade: it could
    # recreate permission rows or normalize unrelated catalog state while the
    # migration is restoring the exact pre-revision registry snapshot.
    if step.is_migration and step.up_revision_id in {
        "0119",
        "0120",
        "0121",
        "0122",
        "0124",
        "p12t14_accounts",
        "p12t14_tg_login",
        "p12t14_tg_runtime",
        "p12t14_tg_recovery",
        "p12t14_tg_retention",
        "p12t12_catalog",
        "0125",
        "0126",
        "0127",
        "0128",
        # 0141 owns the outbox model type, permissions and workspace presets.
        # Running the generic scanner here would make the mapped table a
        # second, uncatalogued model type on legacy upgrade paths.
        "0141",
        # 0148 owns its own approval resource, permissions and presets.
        "0148",
        # Reply evidence adds no generic resource or permission grants.
        "0149",
        # Credential freshness adds no resource, permission or catalog row.
        "0153",
        # Account tariffs are private policy/history, not generic CRUD resources.
        "0154",
        "0155",
        # Restrictive folder policy audit adds no generic resource grants.
        "p12t15_policy_audit",
        # Catalog lifecycle honesty adds no generic resource grants.
        "p12t12_s1_lifecycle",
        # VK metadata changes only existing channel checks.
        "0174",
        # Private maintenance cursors confer no generic model grants.
        "0175",
        # Source lane lifetime adds no resources or permissions.
        "0176",
        # Queue indexes do not change model permissions.
        "0177",
        "0178",
        # Private digest and brief cursors do not own resource or permission rows.
        "0179",
        "0180",
        "0181",
        "0185",
        # Notification payload compatibility has no access catalog effects.
        "0183",
        # Dormant VK storage does not own access catalog rows.
        "0186",
        # Private synthetic effect receipts are not generic CRUD resources.
        "0187",
        # Private personal dashboard state does not reconcile the access catalog.
        "0188",
        # A table rename must not reconcile unrelated grants.
        "0189",
        # Task notes inherit card access and never add generic grants.
        "0190",
        # Source display labels never reconcile the access catalog.
        "0191",
        # The fresh root seeds only its frozen reference rows; first_install owns access catalogs.
        "baseline_0191",
        # Note threads grant no new permissions on either lineage.
        "p22t160_task_note_threads",
        "i_p22t160_note_threads",
    }:
        return
    from scripts.migrations.register_model_types import register_model_types

    print("Applied revision: ", ctx.get_current_revision())

    # Check if this is an upgrade or downgrade
    is_upgrade = step.is_upgrade

    register_model_types(ctx.connection, is_upgrade=is_upgrade)


def _run_migrations_with_connection(connection):
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        dialect_opts={"paramstyle": "named"},
        include_schemas=True,
        compare_type=True,
        compare_server_default=True,
        process_revision_directives=process_revision_directives,
        on_version_apply=on_version_apply,
        version_table_schema=settings.DB_SCHEMA,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    connection = config.attributes.get("connection")
    if connection is not None:
        _run_migrations_with_connection(connection)
        return

    engine = engine_from_config(config.get_section(config.config_ini_section))
    with engine.connect() as connection:
        _run_migrations_with_connection(connection)


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well. By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.
    """
    context.configure(
        url=sync_database_url(settings.POSTGRES_URL),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_path_separator="_",
        include_schemas=True,
        compare_type=True,
        compare_server_default=True,
        process_revision_directives=process_revision_directives,
        version_table_schema=settings.DB_SCHEMA,
    )

    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
