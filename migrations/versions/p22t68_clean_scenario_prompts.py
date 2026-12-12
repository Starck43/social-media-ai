"""Clean legacy `{text}` / `{var}` placeholders from existing agent_scenarios prompts.

Extracts detected PromptVariable keys into `scope["prompt_variables"]` and leaves clean
readable Russian instructions in `base_prompt` (runtime injection is handled by `PromptBuilder`).

Revision ID: p22t68_clean_scenario_prompts
Revises: 0170
Create Date: 2026-12-12
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from app.core.config import settings
from app.services.ai.scenario_prompt_composer import clean_legacy_prompt
from app.types import PromptVariable, ScenarioTaskType

revision: str = "p22t68_clean_scenario_prompts"
down_revision: Union[str, Sequence[str], None] = "0170"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    s = settings.DB_SCHEMA
    conn = op.get_bind()
    scenarios = sa.table(
        "agent_scenarios",
        sa.column("id", sa.Integer),
        sa.column("task_type", sa.String),
        sa.column("base_prompt", sa.Text),
        sa.column("scope", sa.JSON),
        schema=s,
    )
    rows = conn.execute(
        sa.select(scenarios.c.id, scenarios.c.task_type, scenarios.c.base_prompt, scenarios.c.scope)
    ).fetchall()
    for row_id, raw_tt, base_prompt, raw_scope in rows:
        if not base_prompt or "{" not in base_prompt:
            continue
        task_type = ScenarioTaskType.normalize(raw_tt)
        cleaned_prompt, extracted = clean_legacy_prompt(base_prompt, task_type=task_type)
        scope = dict(raw_scope) if isinstance(raw_scope, dict) else {}
        existing_vars = PromptVariable.normalize_list(scope.get("prompt_variables"), task_type=task_type)
        merged_vars = list(existing_vars)
        for key in extracted:
            if key not in merged_vars:
                merged_vars.append(key)
        if not merged_vars:
            merged_vars = PromptVariable.default_for_task_type(task_type)
        scope["prompt_variables"] = merged_vars
        conn.execute(scenarios.update().where(scenarios.c.id == row_id).values(base_prompt=cleaned_prompt, scope=scope))


def downgrade() -> None:
    # Non-destructive prompt normalization: PromptBuilder auto-injects `{text}` and `scope["prompt_variables"]`.
    pass
