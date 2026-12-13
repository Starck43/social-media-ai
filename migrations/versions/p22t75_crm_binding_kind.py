"""Allow `kind = 'crm'` in task_bindings CHECK constraint `ck_task_binding_target_kind`.

Revision ID: p22t75_crm_binding_kind
Revises: p22t75_crm_contacts_template
Create Date: 2026-12-13
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision: str = "p22t75_crm_binding_kind"
down_revision: Union[str, Sequence[str], None] = "p22t75_crm_contacts_template"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "task_bindings"
_CONSTRAINT = "ck_task_binding_target_kind"
_OLD = (
    "(kind = 'social_source' AND connection_id IS NULL) "
    "OR (kind IN ('mail_folder', 'disk_folder') AND source_id IS NULL)"
)
_NEW = (
    "(kind = 'social_source' AND connection_id IS NULL) "
    "OR (kind IN ('mail_folder', 'disk_folder', 'crm') AND source_id IS NULL)"
)


def _replace(expression: str) -> None:
    s = settings.DB_SCHEMA
    op.drop_constraint(_CONSTRAINT, _TABLE, schema=s, type_="check")
    op.create_check_constraint(_CONSTRAINT, _TABLE, expression, schema=s)


def upgrade() -> None:
    _replace(_NEW)


def downgrade() -> None:
    s = settings.DB_SCHEMA
    bind = op.get_bind()
    count = bind.execute(sa.text(f'SELECT count(*) FROM "{s}"."{_TABLE}" WHERE kind = :k'), {"k": "crm"}).scalar()
    if count:
        raise RuntimeError(f"Refusing downgrade: {count} {_TABLE} rows use kind='crm'")
    _replace(_OLD)
