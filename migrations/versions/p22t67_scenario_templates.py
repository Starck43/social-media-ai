"""Add global scenario_templates table and seed base templates per task type.

Revision ID: p22t67_scenario_templates
Revises: 0169
Create Date: 2026-12-12
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from app.core.config import settings

revision: str = "p22t67_scenario_templates"
down_revision: Union[str, Sequence[str], None] = "0169"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SEED_TEMPLATES = [
    {
        "slug": "brand_monitoring",
        "name": "Мониторинг бренда",
        "description": "Упоминания бренда, их тональность, контекст и ключевые слова вокруг них.",
        "task_type": "social",
        "thinking_effort": "medium",
        "include_media": True,
        "content_types": ["text", "image", "video"],
        "analysis_types": ["brand_mentions", "sentiment", "keywords"],
        "prompt_variables": ["platform", "source_name", "date_range", "total_posts", "brands", "payload_instruction"],
        "scope": {"keywords": {"max_keywords": 10}, "relevance_filter": True, "min_confidence": 0.6},
        "base_prompt": (
            "Ты — бренд-аналитик. Найди все упоминания бренда в публикациях и комментариях, "
            "определи тональность каждого упоминания (позитивная, негативная, нейтральная, вопрос) "
            "и выдели ключевые слова и темы, рядом с которыми бренд появляется чаще всего."
        ),
        "is_active": True,
        "sort_order": 10,
    },
    {
        "slug": "competitor_watch",
        "name": "Мониторинг конкурентов",
        "description": "Активность конкурентов, их новые предложения, кампании и реакция аудитории.",
        "task_type": "social",
        "thinking_effort": "medium",
        "include_media": True,
        "content_types": ["text", "image", "video"],
        "analysis_types": ["competitor", "sentiment", "trends"],
        "prompt_variables": [
            "platform",
            "source_name",
            "date_range",
            "total_posts",
            "total_reactions",
            "competitors",
            "payload_instruction",
        ],
        "scope": {},
        "base_prompt": (
            "Ты — аналитик конкурентной разведки. Сравни активность конкурентов: "
            "их новые продукты, акции, инфоповоды и реакцию аудитории. "
            "Покажи, кто из конкурентов активнее, какие форматы вызывают наибольший отклик и почему."
        ),
        "is_active": True,
        "sort_order": 20,
    },
    {
        "slug": "customer_support",
        "name": "Контроль поддержки и обращений",
        "description": "Обращения, жалобы и вопросы клиентов: тональность, срочность и темы проблем.",
        "task_type": "social",
        "thinking_effort": "medium",
        "include_media": True,
        "content_types": ["text", "image", "video"],
        "analysis_types": ["sentiment", "keywords", "intent"],
        "prompt_variables": [
            "platform",
            "source_name",
            "date_range",
            "total_comments",
            "payload_instruction",
        ],
        "scope": {"relevance_filter": True, "min_confidence": 0.6},
        "base_prompt": (
            "Ты — аналитик службы поддержки. Собери обращения, жалобы и вопросы клиентов, "
            "определи их тональность и главную причину обращения. Отдели реальные проблемы, "
            "требующие ответа команды, от обычных обсуждений."
        ),
        "is_active": True,
        "sort_order": 30,
    },
    {
        "slug": "trend_spotter",
        "name": "Поиск трендов и вирусных тем",
        "description": "Новые темы, набирающие обороты, и публикации с высокой вовлечённостью.",
        "task_type": "social",
        "thinking_effort": "medium",
        "include_media": True,
        "content_types": ["text", "image", "video"],
        "analysis_types": ["trends", "keywords", "topics", "viral_detection"],
        "prompt_variables": [
            "platform",
            "source_name",
            "date_range",
            "total_posts",
            "total_reactions",
            "avg_reactions",
            "payload_instruction",
        ],
        "scope": {},
        "base_prompt": (
            "Ты — тренд-аналитик. Определи, какие темы набирают обороты в публикациях, "
            "и выдели публикации с необычно высоким откликом аудитории. "
            "Отдельно отметь новые темы, которые только появились в обсуждениях."
        ),
        "is_active": True,
        "sort_order": 40,
    },
    {
        "slug": "toxicity_guard",
        "name": "Контроль токсичности и рисков",
        "description": "Резкий, оскорбительный и конфликтный контент в постах и комментариях.",
        "task_type": "social",
        "thinking_effort": "low",
        "include_media": False,
        "content_types": ["text"],
        "analysis_types": ["toxicity", "sentiment"],
        "prompt_variables": ["platform", "source_name", "date_range", "total_comments", "trigger_condition"],
        "scope": {},
        "base_prompt": (
            "Ты — модератор контента и специалист по репутационным рискам. "
            "Найди резкие, оскорбительные и провокационные высказывания, оцени уровень токсичности "
            "и кратко объясни, почему каждое сообщение требует внимания."
        ),
        "is_active": True,
        "sort_order": 50,
    },
    {
        "slug": "user_activity_tracker",
        "name": "Отслеживание активности и мероприятий",
        "description": "Хронология публикаций, комментариев, лайков и участия авторов в событиях по дням.",
        "task_type": "social",
        "thinking_effort": "high",
        "include_media": True,
        "content_types": ["text", "image", "video"],
        "analysis_types": ["topics", "sentiment", "engagement", "influencer"],
        "prompt_variables": [
            "platform",
            "source_name",
            "source_type",
            "date_range",
            "total_posts",
            "user_activity_summary",
            "liked_posts_count",
            "comments_to_others_count",
            "payload_instruction",
        ],
        "scope": {},
        "base_prompt": (
            "Проанализируй активность авторов и сообществ по дням. "
            "Для каждого значимого события зафиксируй тип действия (пост, комментарий, реакция), "
            "контекст, упомянутых людей, бренды или мероприятия и краткий итог."
        ),
        "is_active": True,
        "sort_order": 60,
    },
    {
        "slug": "mail_urgent_triage",
        "name": "Срочные письма и договорённости",
        "description": "Выделение срочных обращений, обязательств, сроков и вопросов без ответа в переписке.",
        "task_type": "mail",
        "thinking_effort": "medium",
        "include_media": False,
        "content_types": ["text"],
        "analysis_types": [],
        "prompt_variables": ["source_name", "date_range", "payload_instruction"],
        "scope": {},
        "base_prompt": (
            "Ты — ассистент по разбору деловой переписки. Проанализируй письма и сообщения: "
            "выдели срочные запросы, конкретные договорённости, сроки исполнения и вопросы, ожидающие ответа."
        ),
        "is_active": True,
        "sort_order": 110,
    },
    {
        "slug": "document_review",
        "name": "Проверка документов и рисков",
        "description": "Ключевые условия, суммы, сроки, обязательства сторон и спорные моменты в документах.",
        "task_type": "documents",
        "thinking_effort": "high",
        "include_media": True,
        "content_types": ["text", "image"],
        "analysis_types": [],
        "prompt_variables": ["source_name", "date_range", "payload_instruction"],
        "scope": {},
        "base_prompt": (
            "Ты — эксперт по проверке рабочих документов. Изучи содержимое материалов: "
            "зафиксируй основные условия, суммы, даты, обязательства сторон, расхождения и потенциальные риски."
        ),
        "is_active": True,
        "sort_order": 210,
    },
    {
        "slug": "general_summary",
        "name": "Краткая сводка материалов",
        "description": "Универсальный разбор произвольных данных с выделением сути, фактов и следующих шагов.",
        "task_type": "general",
        "thinking_effort": "medium",
        "include_media": True,
        "content_types": ["text", "image", "video"],
        "analysis_types": [],
        "prompt_variables": ["source_name", "date_range", "payload_instruction"],
        "scope": {},
        "base_prompt": (
            "Ты — универсальный аналитик. Систематизируй предоставленные материалы, "
            "выдели главные факты, ключевые выводы и рекомендуемые следующие шаги."
        ),
        "is_active": True,
        "sort_order": 310,
    },
]


def upgrade() -> None:
    s = settings.DB_SCHEMA
    table = op.create_table(
        "scenario_templates",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("task_type", sa.String(length=32), nullable=False, server_default="social"),
        sa.Column("thinking_effort", sa.String(length=16), nullable=False, server_default="medium"),
        sa.Column("include_media", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("content_types", sa.JSON(), nullable=True),
        sa.Column("analysis_types", sa.JSON(), nullable=True),
        sa.Column("prompt_variables", sa.JSON(), nullable=True),
        sa.Column("scope", sa.JSON(), nullable=True),
        sa.Column("base_prompt", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="100"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "task_type IN ('social', 'mail', 'documents', 'general')", name="ck_scenario_templates_task_type"
        ),
        sa.CheckConstraint(
            "thinking_effort IN ('low', 'medium', 'high')", name="ck_scenario_templates_thinking_effort"
        ),
        schema=s,
    )
    op.create_index("ux_scenario_templates_slug", "scenario_templates", ["slug"], unique=True, schema=s)
    op.create_index(
        "ix_scenario_templates_task_type_active",
        "scenario_templates",
        ["task_type", "is_active", "sort_order"],
        schema=s,
    )
    op.bulk_insert(table, _SEED_TEMPLATES)


def downgrade() -> None:
    s = settings.DB_SCHEMA
    op.drop_index("ix_scenario_templates_task_type_active", table_name="scenario_templates", schema=s)
    op.drop_index("ux_scenario_templates_slug", table_name="scenario_templates", schema=s)
    op.drop_table("scenario_templates", schema=s)
