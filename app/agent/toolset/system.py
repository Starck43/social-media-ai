"""Tools: system status and durable memory."""

from __future__ import annotations

from typing import Any

from app.agent.tools import tool


@tool(
    name="system_status",
    description="Состояние системы: очередь задач, расписания, расходы на LLM за сегодня.",
    parameters={"type": "object", "properties": {}, "required": []},
    required_permission="scheduling.job.view",
)
async def system_status() -> dict[str, Any]:
    from app.core.tenant_context import TenantContextError, current_tenant_id
    from app.models import Job
    from app.services.tenancy.limits import enabled_schedule_count
    from app.services.tenancy.resolver import current_daily_cost_limit, daily_cost_today

    tenant_id = current_tenant_id()
    if tenant_id is None:
        raise TenantContextError("System status requires a selected workspace")
    active_schedules = await enabled_schedule_count(tenant_id)

    pending = await Job.objects.filter(status="pending").count()
    running = await Job.objects.filter(status="running").count()
    failed = await Job.objects.filter(status="failed").count()

    daily_cost = await daily_cost_today()
    cap = await current_daily_cost_limit()

    return {
        "jobs": {"pending": pending, "running": running, "failed": failed},
        "schedules_active": active_schedules,
        "llm_cost_today_usd": round(daily_cost, 4),
        "llm_cost_cap_usd": cap,
    }


@tool(
    name="memory_set",
    description="Сохранить факт в постоянную память агента (например, «уровень внимания: высокий»).",
    parameters={
        "type": "object",
        "properties": {
            "key": {"type": "string", "description": "Короткий ключ факта"},
            "value": {"type": "string", "description": "Значение; пустая строка = удалить"},
        },
        "required": ["key", "value"],
    },
    required_permission="agent.memory.update",
)
async def memory_set(key: str, value: str) -> dict[str, Any]:
    from app.models.managers.agent_memory_manager import agent_memory

    value = (value or "").strip()
    await agent_memory.write(key.strip(), value or None)
    return {"status": "saved" if value else "deleted", "key": key.strip()}


@tool(
    name="memory_get",
    description="Прочитать постоянную память агента (все факты или один по ключу).",
    parameters={
        "type": "object",
        "properties": {"key": {"type": "string", "description": "Ключ факта; пусто = все факты"}},
        "required": [],
    },
    required_permission="agent.memory.view",
)
async def memory_get(key: str | None = None) -> dict[str, Any]:
    from app.models.managers.agent_memory_manager import agent_memory

    if key:
        value = await agent_memory.read(key.strip())
        return {"key": key.strip(), "value": value}
    return {"facts": await agent_memory.as_dict()}
