"""Disposable owner-continuation attempts; never an operational migration."""

import os
import stat
from pathlib import Path

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t105_owner_attempt"
down_revision = "p22t105_vk_generation"
branch_labels = None
depends_on = None
_SCHEMA = "t105_attempt_stage"


def _fixture():
    configured = os.environ.get("T105_ATTEMPT_ROOT")
    if not configured or settings.DB_SCHEMA != "t12_drill":
        raise RuntimeError("owner-attempt migration requires the dedicated fixture")
    root = Path(configured).resolve(strict=True)
    if not root.name.startswith("t105-owner-attempt-"):
        raise RuntimeError("owner-attempt migration requires the dedicated fixture")
    for subpath in (root, root / "data", root / "socket"):
        info = subpath.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError("owner-attempt migration requires the dedicated fixture")
    bind = op.get_bind()
    if not bind.scalar(
        sa.text(
            "SELECT current_database() = 't105_owner_attempts' "
            "AND current_setting('cluster_name') = 't105_owner_attempt_fixture' "
            "AND inet_server_addr() IS NULL AND current_setting('listen_addresses') = '' "
            "AND current_setting('data_directory') = :data"
        ),
        {"data": str(root / "data")},
    ):
        raise RuntimeError("owner-attempt migration requires the dedicated fixture")
    return bind


def upgrade():
    _fixture()
    op.execute(f"CREATE SCHEMA {_SCHEMA}")
    op.create_table(
        "attempts",
        sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("policy_pin", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column(
            "expires_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now() + interval '10 minutes'"),
        ),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("expires_at > created_at", name="ck_owner_attempt_window"),
        sa.CheckConstraint(
            "consumed_at IS NULL OR (consumed_at >= created_at AND consumed_at < expires_at)",
            name="ck_owner_attempt_consumed",
        ),
        schema=_SCHEMA,
    )
    op.create_table(
        "receipts",
        sa.Column("attempt_id", sa.Uuid(), sa.ForeignKey(f"{_SCHEMA}.attempts.id"), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("policy_pin", sa.String(length=64), nullable=False),
        sa.Column("origin", sa.String(length=17), sa.Computed("'synthetic_fixture'", persisted=True), nullable=False),
        sa.Column("recorded_by", sa.String(length=63), nullable=False, server_default=sa.text("SESSION_USER")),
        sa.Column(
            "recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()")
        ),
        schema=_SCHEMA,
    )
    op.execute(f"REVOKE ALL ON SCHEMA {_SCHEMA} FROM PUBLIC")
    op.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA {_SCHEMA} FROM PUBLIC")


def downgrade():
    bind = _fixture()
    op.execute(f"LOCK TABLE {_SCHEMA}.attempts, {_SCHEMA}.receipts IN ACCESS EXCLUSIVE MODE NOWAIT")
    if bind.scalar(sa.text(f"SELECT EXISTS (SELECT FROM {_SCHEMA}.attempts)")):
        raise RuntimeError("Retained owner-attempt fixture rows prevent downgrade")
    op.drop_table("receipts", schema=_SCHEMA)
    op.drop_table("attempts", schema=_SCHEMA)
    op.execute(f"DROP SCHEMA {_SCHEMA}")
