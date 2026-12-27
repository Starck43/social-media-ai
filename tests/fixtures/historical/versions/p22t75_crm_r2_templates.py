"""Seed R2 `crm` scenario templates: duplicate contacts, upcoming birthdays (P14-T04), deals digest.

Revision ID: p22t75_crm_r2_templates
Revises: p22t75_crm_binding_kind
Create Date: 2026-12-13
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision: str = "p22t75_crm_r2_templates"
down_revision: Union[str, Sequence[str], None] = "p22t75_crm_binding_kind"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SLUGS: tuple[str, ...] = (
    "crm_duplicate_contacts",
    "crm_upcoming_birthdays",
    "crm_deals_digest",
)

# Neutral `crm.*` parameters only; provider field names live exclusively in `scope.crm.field_mapping`.
# Connections are never stored in templates — the user chooses connections at instantiation.
_TEMPLATES = [
    {
        "slug": "crm_duplicate_contacts",
        "name": "Поиск дублей контактов в CRM",
        "description": (
            "Находит возможные дубликаты контактов в подключённой CRM по ключу сопоставления (email, телефон или "
            "внешний ID) с группировкой по каждому подключению. Только чтение и пробный предпросмотр без изменений."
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
                "destination": "preview",
                "dry_run": True,
                "max_items": 200,
                "field_mapping": {
                    "display_name": "NAME",
                    "last_name": "LAST_NAME",
                    "email": "EMAIL",
                    "phone": "PHONE",
                },
            },
            "crm_mode": "duplicates",
            "pii": {
                "fields": "mapping_only",
                "birthdate": "encrypted",
                "custom_fields": "allowlist",
                "plaintext_in_artifacts": False,
            },
        },
        "base_prompt": (
            "Ты помогаешь найти дубликаты контактов в CRM. Используй только поля из crm.field_mapping, "
            "группируй найденные совпадения отдельно по каждому подключению и не выводи открытый текст ПДн "
            "в сводке и артефактах. Никаких изменений и записей в CRM не выполняй."
        ),
        "is_active": True,
        "sort_order": 410,
    },
    {
        "slug": "crm_upcoming_birthdays",
        "name": "Ближайшие дни рождения и черновики поздравлений",
        "description": (
            "Отбирает контакты с ближайшими днями рождения по расписанию напоминаний 7/3/1 день (P14-T04) и "
            "готовит безопасные черновики поздравлений. Отправка требует согласия контакта и подтверждения."
        ),
        "task_type": "crm",
        "thinking_effort": "medium",
        "include_media": False,
        "content_types": ["text"],
        "analysis_types": [],
        "prompt_variables": ["source_name", "date_range", "payload_instruction"],
        "scope": {
            "crm": {
                "entity_kind": "contact",
                "dedup_key": "external_id",
                "destination": "preview",
                "dry_run": True,
                "max_items": 200,
                "field_mapping": {
                    "display_name": "NAME",
                    "last_name": "LAST_NAME",
                    "birthdate": "BIRTHDATE",
                },
            },
            "crm_mode": "birthdays",
            "greetings": {
                "contract": "p14_t04",
                "reminder_days": [7, 3, 1],
                "lookahead_days": 7,
                "allowlisted_context_keys": [
                    "display_name",
                    "event_type",
                    "company_title",
                    "post",
                    "years_turning",
                    "tone",
                ],
                "tone": "warm_professional",
                "approval_capability": "crm.greeting_send.v1",
                "send_enabled": False,
            },
            "pii": {
                "fields": "mapping_only",
                "birthdate": "encrypted",
                "custom_fields": "allowlist",
                "plaintext_in_artifacts": False,
            },
        },
        "base_prompt": (
            "Ты помогаешь подготовить черновики поздравлений с днём рождения по правилам P14-T04 "
            "(напоминания за 7, 3 и 1 день). Используй только разрешённые поля из crm.field_mapping, "
            "не включай открытые даты рождения и ПДн в артефакты и не отправляй сообщения без подтверждения."
        ),
        "is_active": True,
        "sort_order": 420,
    },
    {
        "slug": "crm_deals_digest",
        "name": "Дайджест сделок из CRM",
        "description": (
            "Собирает дайджест открытых сделок из подключённой CRM с разбивкой по стадиям и отметкой "
            "зависших сделок без обновлений. Несколько подключений группируются раздельно, только чтение."
        ),
        "task_type": "crm",
        "thinking_effort": "medium",
        "include_media": False,
        "content_types": ["text"],
        "analysis_types": [],
        "prompt_variables": ["source_name", "date_range", "payload_instruction"],
        "scope": {
            "crm": {
                "entity_kind": "deal",
                "dedup_key": "external_id",
                "destination": "preview",
                "dry_run": True,
                "max_items": 200,
                "filter": {"CLOSED": False},
                "field_mapping": {
                    "title": "TITLE",
                    "stage_id": "STAGE_ID",
                    "opportunity": "OPPORTUNITY",
                    "currency_id": "CURRENCY_ID",
                    "date_modify": "DATE_MODIFY",
                },
            },
            "crm_mode": "deals_digest",
            "digest": {
                "stale_days": 7,
                "group_by_connection": True,
                "group_by_stage": True,
            },
            "pii": {
                "fields": "mapping_only",
                "birthdate": "encrypted",
                "custom_fields": "allowlist",
                "plaintext_in_artifacts": False,
            },
        },
        "base_prompt": (
            "Ты готовишь дайджест открытых сделок из CRM. Используй только поля из crm.field_mapping, "
            "выдели стадии и сделки без обновлений, сгруппируй результат по каждому подключению и не переноси "
            "персональные данные клиентов в артефакты. Стадии и поля сделок в CRM не изменяй."
        ),
        "is_active": True,
        "sort_order": 430,
    },
]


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


def _with_seed_marker(item: dict) -> dict:
    return {**item, "scope": {**item["scope"], "seeded_by": revision}}


def upgrade() -> None:
    table = _table()
    bind = op.get_bind()
    existing = set(bind.execute(sa.select(table.c.slug).where(table.c.slug.in_(_SLUGS))).scalars().all())
    missing = [_with_seed_marker(item) for item in _TEMPLATES if item["slug"] not in existing]
    if missing:
        op.bulk_insert(table, missing)


def downgrade() -> None:
    table = _table()
    bind = op.get_bind()
    rows = bind.execute(sa.select(table.c.slug, table.c.scope).where(table.c.slug.in_(_SLUGS))).all()
    owned_slugs = [slug for slug, scope in rows if isinstance(scope, dict) and scope.get("seeded_by") == revision]
    if owned_slugs:
        op.execute(table.delete().where(table.c.slug.in_(owned_slugs)))
