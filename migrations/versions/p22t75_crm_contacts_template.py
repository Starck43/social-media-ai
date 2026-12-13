"""Seed the `crm` template «contacts from CRM into the contact core» (dry-run first run, dedup, PII rules).

Revision ID: p22t75_crm_contacts_template
Revises: p22t75_crm_task_type
Create Date: 2026-12-13
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision: str = "p22t75_crm_contacts_template"
down_revision: Union[str, Sequence[str], None] = "p22t75_crm_task_type"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SLUG = "crm_contacts_to_core"

# `scope.crm` mirrors the typed `crm.read` parameters (app.services.task_parameters.CrmReadParameters); the
# connection is chosen by the user at instantiation and is never stored in the template.
_TEMPLATE = {
    "slug": _SLUG,
    "name": "Контакты из CRM в контактное ядро",
    "description": (
        "Читает контакты из подключённой CRM, убирает дубликаты и готовит их для контактного ядра. "
        "Первый запуск — пробный: показывает, что будет создано, и ничего не записывает до подтверждения."
    ),
    "task_type": "crm",
    "thinking_effort": "low",
    "include_media": False,
    "content_types": ["text"],
    "analysis_types": [],
    "prompt_variables": ["source_name", "date_range", "payload_instruction"],
    "scope": {
        "crm": {
            "entity_kind": "contact",
            "dedup_key": "email",
            "destination": "contact_core",
            "dry_run": True,
            "max_items": 200,
        },
        "pii": {"fields": "mapping_only", "birthdate": "encrypted", "custom_fields": "allowlist"},
    },
    "base_prompt": (
        "Ты помогаешь перенести контакты из CRM в контактное ядро. Сопоставь только поля из заданного соответствия, "
        "не выводи персональные данные за его пределами, отметь найденные дубликаты по ключу сопоставления "
        "и опиши, что будет создано или обновлено. При пробном запуске ничего не записывай."
    ),
    "is_active": True,
    "sort_order": 400,
}


def _table() -> sa.Table:
    return sa.table(
        "scenario_templates",
        sa.column("slug", sa.String),
        sa.column("name", sa.String),
        sa.column("description", sa.Text),
        sa.column("task_type", sa.String),
        sa.column("thinking_effort", sa.String),
        sa.column("include_media", sa.Boolean),
        sa.column("content_types", sa.JSON),
        sa.column("analysis_types", sa.JSON),
        sa.column("prompt_variables", sa.JSON),
        sa.column("scope", sa.JSON),
        sa.column("base_prompt", sa.Text),
        sa.column("is_active", sa.Boolean),
        sa.column("sort_order", sa.Integer),
        schema=settings.DB_SCHEMA,
    )


def upgrade() -> None:
    table = _table()
    bind = op.get_bind()
    exists = bind.execute(sa.select(sa.func.count()).select_from(table).where(table.c.slug == _SLUG)).scalar()
    if not exists:
        op.bulk_insert(table, [_TEMPLATE])


def downgrade() -> None:
    table = _table()
    op.execute(table.delete().where(table.c.slug == _SLUG))
