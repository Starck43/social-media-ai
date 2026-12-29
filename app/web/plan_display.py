"""Presentation of the canonical workspace plan catalog."""

from typing import Any

from app.models.tenancy.tenant import Tenant

#: The comparison table's rows: what each tier is compared on.
#:
#: The wording lives here, next to the numbers it describes, rather than in the
#: template — so the pricing page and `Tenant.PLAN_LIMITS` cannot drift into
#: showing a limit the runtime does not enforce. `key` is the `PLAN_LIMITS` key,
#: which is also how the template looks up this row's usage counter.
#:
#: `None` renders as ∞; a boolean renders as a tick or a dash.
PLAN_ROWS: tuple[dict[str, Any], ...] = (
    {"key": "max_sources", "label": "Источники", "unit": "шт"},
    {"key": "daily_cost_limit", "label": "Бюджет на ИИ в сутки", "unit": "$"},
    {"key": "max_channels", "label": "Каналы доставки", "unit": "шт"},
    {"key": "max_scenarios", "label": "Сценарии агента", "unit": "шт"},
    {"key": "max_team_members", "label": "Участники команды", "unit": "чел"},
    {"key": "max_tasks", "label": "Включённые расписания", "unit": "шт"},
    {"key": "retention_days", "label": "Хранение журнала действий", "unit": "дн."},
    {"key": "allow_auto_actions", "label": "Авто-комментарии", "unit": ""},
    {"key": "allow_learning", "label": "Обучение агента", "unit": ""},
    {"key": "allow_reflection", "label": "Рефлексия", "unit": ""},
)


#: Plan -> the value shown in its column for each row. Built from
#: `PLAN_LIMITS` so a new tier appears without touching the template, and a
#: changed number appears everywhere it is shown.
def plan_table(overrides: dict[str, dict] | None = None) -> list[dict[str, Any]]:
    rows = []
    for row in PLAN_ROWS:
        entry = {"key": row["key"], "label": row["label"]}
        for plan in Tenant.PLANS:
            value = (overrides or {}).get(plan, Tenant.PLAN_LIMITS[plan]).get(row["key"])
            if row["unit"] == "$" and isinstance(value, (int, float)):
                value = f"${value:g}"
            elif isinstance(value, (int, float)) and row["unit"] == "дн.":
                value = f"{value} дн."
            entry[plan] = value
        rows.append(entry)
    return rows


def plan_labels() -> dict[str, str]:
    return {plan: Tenant.PLAN_LIMITS[plan]["label"] for plan in Tenant.PLANS}
