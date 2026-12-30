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
    # Check the pre-existing data under a writer-excluding lock before making
    # any changes. Report only the number of conflicting address groups.
    conn = op.get_bind()
    users = sa.Table("users", sa.MetaData(), sa.Column("email", sa.String(100)), schema=S)
    qualified = conn.dialect.identifier_preparer.format_table(users)
    op.execute(sa.text(f"LOCK TABLE {qualified} IN SHARE ROW EXCLUSIVE MODE"))
    normalized = sa.func.lower(users.c.email)
    collisions = sa.select(normalized).group_by(normalized).having(sa.func.count() > 1).subquery()
    groups = conn.scalar(sa.select(sa.func.count()).select_from(collisions))
    if groups:
        raise RuntimeError(
            f"Cannot enforce unique account email: {groups} case-insensitive collision groups. "
            "Resolve conflicts with verified owners separately; no account was changed."
        )
    op.create_index("uq_users_email_ci", "users", [sa.text("lower(email)")], unique=True, schema=S)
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
    op.drop_index("uq_users_email_ci", table_name="users", schema=S)
