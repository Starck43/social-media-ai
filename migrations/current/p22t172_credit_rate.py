"""Bind the managed credit multiplier to immutable dispatch evidence."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t172_credit_rate"
down_revision = "0006"
branch_labels = None
depends_on = None

_TABLE = "llm_token_allowance_reservations"
_CHECK = "ck_llm_token_allowance_reservation_rate"


def upgrade():
    # Existing reservations, including unsettled holds, were charged at one.
    op.add_column(
        _TABLE, sa.Column("credit_rate", sa.Integer, nullable=False, server_default="1"), schema=settings.DB_SCHEMA
    )
    op.create_check_constraint(
        _CHECK,
        _TABLE,
        "credit_rate BETWEEN 1 AND 5 AND (funding_class = 'platform' OR credit_rate = 1)",
        schema=settings.DB_SCHEMA,
    )


def downgrade():
    db = op.get_bind()
    table = db.dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA) + "." + _TABLE
    db.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if db.scalar(sa.text(f"SELECT EXISTS(SELECT FROM {table} WHERE credit_rate <> 1)")):
        raise RuntimeError("weighted_ai_credit_history_inverse_refused")
    op.drop_constraint(_CHECK, _TABLE, schema=settings.DB_SCHEMA)
    op.drop_column(_TABLE, "credit_rate", schema=settings.DB_SCHEMA)
