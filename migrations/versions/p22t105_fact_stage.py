"""Private synthetic finalization stage. Not a deployable migration."""

import os
from pathlib import Path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, OID

from app.core.config import settings

revision = "p22t105_fact_stage"
down_revision = "p22t105_vk_generation"
branch_labels = None
depends_on = None
_SCHEMA = "t105_finalization_stage"


def _require_private_fixture():
    root_setting = os.environ.get("T105_FACT_STAGE_ROOT")
    if settings.DB_SCHEMA != "t12_drill" or not root_setting:
        raise RuntimeError("Finalization storage migration is isolated fixture-only")
    root = Path(root_setting).resolve(strict=True)
    if not root.name.startswith("t105-finalization-") or not op.get_bind().scalar(
        sa.text(
            "SELECT current_database() = 't105_finalized_stage' AND inet_server_addr() IS NULL "
            "AND current_setting('listen_addresses') = '' "
            "AND current_setting('cluster_name') = 't105_finalization_fixture' "
            "AND current_setting('data_directory') = :data_directory"
        ),
        {"data_directory": str(root / "data")},
    ):
        raise RuntimeError("Finalization storage migration is isolated fixture-only")


def upgrade():
    _require_private_fixture()
    # No members, credentials, role creation or grants. These records are not
    # exposed through ordinary application metadata/create_all.
    op.execute("CREATE SCHEMA t105_finalization_stage")
    op.execute("REVOKE ALL ON SCHEMA t105_finalization_stage FROM PUBLIC")
    op.create_table(
        "witnesses",
        sa.Column("attempt_id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("credential_id", sa.Integer(), nullable=False),
        sa.Column("expected_generation", sa.Uuid(), nullable=False),
        sa.Column("subject_id", sa.BigInteger(), nullable=False),
        sa.Column("app_id", sa.String(20), nullable=False),
        sa.Column("method", sa.String(40), nullable=False),
        sa.Column("policy_revision", sa.Uuid(), nullable=False),
        sa.Column("effective_scopes", ARRAY(sa.Text()), nullable=False),
        sa.Column("required_scopes", ARRAY(sa.Text()), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attested_by", OID(), nullable=False, server_default=sa.text("(SESSION_USER::regrole)::oid")),
        sa.CheckConstraint(
            "tenant_id > 0 AND owner_id > 0 AND credential_id > 0 AND subject_id > 0", name="positive_ids"
        ),
        sa.CheckConstraint("method = 'newsfeed.search'", name="bounded_method"),
        schema=_SCHEMA,
    )
    op.create_table(
        "finalized_facts",
        sa.Column("attempt_id", sa.Uuid(), sa.ForeignKey(f"{_SCHEMA}.witnesses.attempt_id"), primary_key=True),
        sa.Column("credential_id", sa.Integer(), nullable=False),
        sa.Column("generation", sa.Uuid(), nullable=False, unique=True),
        sa.Column("finalized_by", OID(), nullable=False, server_default=sa.text("(SESSION_USER::regrole)::oid")),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.clock_timestamp()),
        sa.Column(
            "membership_basis", sa.String(24), sa.Computed("'point_in_time_only'", persisted=True), nullable=False
        ),
        schema=_SCHEMA,
    )
    op.execute(
        "REVOKE ALL ON TABLE t105_finalization_stage.witnesses, t105_finalization_stage.finalized_facts FROM PUBLIC"
    )


def downgrade():
    _require_private_fixture()
    op.execute(
        "LOCK TABLE t105_finalization_stage.witnesses, t105_finalization_stage.finalized_facts IN ACCESS EXCLUSIVE MODE NOWAIT"
    )
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT FROM t105_finalization_stage.witnesses)")):
        raise RuntimeError("Protected finalization fixture evidence prevents downgrade")
    op.drop_table("finalized_facts", schema=_SCHEMA)
    op.drop_table("witnesses", schema=_SCHEMA)
    # Refuse unrelated objects in the namespace; do not cascade.
    op.execute("DROP SCHEMA t105_finalization_stage")
