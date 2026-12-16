"""Internal staging tables; deliberately not registered in application Base."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, OID

SCHEMA = "t105_finalization_stage"
DATABASE = "t105_finalized_stage"
ATTESTOR = "t105_stage_attestor"
FINALIZER = "t105_stage_finalizer"
stage_metadata = sa.MetaData(schema=SCHEMA)

witnesses = sa.Table(
    "witnesses",
    stage_metadata,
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
    sa.CheckConstraint("tenant_id > 0 AND owner_id > 0 AND credential_id > 0 AND subject_id > 0", name="positive_ids"),
    sa.CheckConstraint("method = 'newsfeed.search'", name="bounded_method"),
)

finalized_facts = sa.Table(
    "finalized_facts",
    stage_metadata,
    sa.Column("attempt_id", sa.Uuid(), sa.ForeignKey(f"{SCHEMA}.witnesses.attempt_id"), primary_key=True),
    sa.Column("credential_id", sa.Integer(), nullable=False),
    sa.Column("generation", sa.Uuid(), nullable=False, unique=True),
    sa.Column("finalized_by", OID(), nullable=False, server_default=sa.text("(SESSION_USER::regrole)::oid")),
    sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.clock_timestamp()),
    sa.Column("membership_basis", sa.String(24), sa.Computed("'point_in_time_only'", persisted=True), nullable=False),
)
