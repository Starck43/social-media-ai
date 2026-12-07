"""Add 'max' value to PostgreSQL platform_type enum.

Placeholder revision ``p22t51_platform_type_max`` (numbered at merge per
COLLABORATION#migration-numbering-and-parallel-tasks). PostgreSQL 12+ allows
``ALTER TYPE ... ADD VALUE`` inside a transaction as long as the new label is
not referenced within the same transaction.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision = "p22t51_platform_type_max"
down_revision = "0165"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = settings.DB_SCHEMA
    op.execute(f"ALTER TYPE \"{schema}\".platform_type ADD VALUE IF NOT EXISTS 'max'")


def downgrade() -> None:
    schema = settings.DB_SCHEMA
    bind = op.get_bind()
    count = bind.execute(
        sa.text(f'SELECT COUNT(*) FROM "{schema}".platforms WHERE platform_type::text = :val'),
        {"val": "max"},
    ).scalar_one()
    if count:
        raise RuntimeError(f"Cannot downgrade while {count} platform row(s) use platform_type='max'")
    # PostgreSQL cannot drop an enum member; empty schemas keep the inert 'max' label.
