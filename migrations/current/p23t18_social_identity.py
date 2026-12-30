"""Store explicit provider-account sign-in bindings. No email-based backfill."""

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p23t18_social_identity"
down_revision = "0015"
branch_labels = None
depends_on = None

S = settings.DB_SCHEMA


def upgrade():
    op.create_table(
        "social_auth_bindings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey(f"{S}.users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider_id", sa.String(16), nullable=False),
        sa.Column("provider_subject", sa.String(255), nullable=False),
        sa.UniqueConstraint("provider_id", "provider_subject", name="uq_social_auth_subject"),
        sa.UniqueConstraint("user_id", "provider_id", name="uq_social_auth_user_provider"),
        sa.CheckConstraint("provider_id IN ('google', 'yandex')", name="ck_social_auth_provider"),
        schema=S,
    )


def downgrade():
    bindings = sa.Table("social_auth_bindings", sa.MetaData(), sa.Column("id", sa.Integer()), schema=S)
    op.execute(
        sa.text(
            f"LOCK TABLE {op.get_bind().dialect.identifier_preparer.format_table(bindings)} IN ACCESS EXCLUSIVE MODE"
        )
    )
    if op.get_bind().scalar(sa.select(sa.exists(sa.select(bindings.c.id)))):
        raise RuntimeError("Cannot remove populated sign-in bindings; doing so could lock users out.")
    op.drop_table("social_auth_bindings", schema=S)
