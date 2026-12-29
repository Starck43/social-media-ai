"""Record an explicit workspace audience; do not classify historic provider data."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "i_p22t183f1_contact_audience"
down_revision = "i_p22t183_contact_decisions"
branch_labels = None
depends_on = None

S = settings.DB_SCHEMA


def upgrade():
    op.add_column(
        "contacts",
        sa.Column("workspace_shared", sa.Boolean(), nullable=False, server_default=sa.false()),
        schema=S,
    )


def downgrade():
    # Removing the audience check would re-expose unclassified contact data.
    raise RuntimeError("contact_audience_inverse_refused")
