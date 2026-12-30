"""Allow disk_folder target bindings on task_bindings.

Revision ID: p22t28_disk_folder_binding
Revises: 0168
Create Date: 2026-12-10

Rollback procedure (must run before ``alembic downgrade 0168`` if any
``disk_folder`` bindings were published on the target schema)::

    DELETE FROM "<schema>".task_plan_revisions r
    USING "<schema>".task_bindings b
    WHERE b.tenant_id = r.tenant_id
      AND b.task_id = r.task_id
      AND b.revision = r.revision
      AND b.kind = 'disk_folder';

Deleting the affected ``task_plan_revisions`` rows cascades to their
``task_bindings`` rows so the original two-kind constraint can be restored
without leaving unvalidatable revisions behind.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision: str = "p22t28_disk_folder_binding"
down_revision: Union[str, Sequence[str], None] = "0168"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NEW_CHECK = (
    "(kind = 'social_source' AND connection_id IS NULL) "
    "OR (kind IN ('mail_folder', 'disk_folder') AND source_id IS NULL)"
)
_OLD_CHECK = "(kind = 'social_source' AND connection_id IS NULL) " "OR (kind = 'mail_folder' AND source_id IS NULL)"


def upgrade() -> None:
    s = settings.DB_SCHEMA
    op.drop_constraint("ck_task_binding_target_kind", "task_bindings", schema=s, type_="check")
    op.create_check_constraint("ck_task_binding_target_kind", "task_bindings", _NEW_CHECK, schema=s)


def downgrade() -> None:
    s = settings.DB_SCHEMA
    op.execute(
        sa.text(
            f"""DO $$ BEGIN
            LOCK TABLE "{s}".task_bindings IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT 1 FROM "{s}".task_bindings WHERE kind = 'disk_folder') THEN
                RAISE EXCEPTION 'Cannot downgrade while disk_folder bindings exist';
            END IF;
            END $$"""
        )
    )
    op.drop_constraint("ck_task_binding_target_kind", "task_bindings", schema=s, type_="check")
    op.create_check_constraint("ck_task_binding_target_kind", "task_bindings", _OLD_CHECK, schema=s)
