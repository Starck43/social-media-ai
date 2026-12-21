"""Read schedule receipts, preview plans and send confirmed digests."""

from __future__ import annotations

from typing import Any

from app.agent.tools import tool
from app.services.task_contracts import agent_task_url

_TASK_READ_ERRORS = {
    "task_read_forbidden": "Нет доступа к задаче этого workspace.",
    "task_result_invalid": "Укажите сохранённую задачу этого workspace.",
    "task_read_unconfirmed": "Не удалось безопасно прочитать задачу. Попробуйте позже.",
}


def _task_read_error(code: str) -> dict[str, str]:
    """Use fixed messages so DB and provider exception text stays private."""
    if code not in _TASK_READ_ERRORS:
        code = "task_read_unconfirmed"
    return {"error": _TASK_READ_ERRORS[code], "code": code}


def _json_preview(preview: Any) -> Any:
    """Entitlement previews are dataclass dicts whose sequences are tuples.

    Tool results are validated against a JSON schema, and a tuple fails it,
    which surfaced as "Invalid tool result" for every valid plan.
    """
    if not isinstance(preview, dict):
        return preview
    result = dict(preview)
    for key in ("required", "denials"):
        value = result.get(key)
        if isinstance(value, tuple):
            result[key] = list(value)
    return result


@tool(
    name="task_list",
    description="Показать все задачи (cron): имя, выражение, тип задачи, активность, время следующего запуска.",
    parameters={"type": "object", "properties": {}, "required": []},
    required_permission="scheduling.task.view",
)
async def task_list() -> list[dict[str, Any]]:
    from app.services.task_results import schedule_history

    return _schedule_rows(await schedule_history())


def _schedule_rows(rows):
    from datetime import timezone
    from zoneinfo import ZoneInfo

    from app.core.config import settings

    tz = ZoneInfo(settings.SCHEDULER_TIMEZONE)

    def _fmt(dt):
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(tz).strftime("%d.%m.%Y %H:%M")

    return [
        {
            "name": t.name,
            "id": t.id,
            "task_url": agent_task_url(t.id),
            "cron": t.cron_expr,
            "job_type": t.job_type,
            "active": t.is_active,
            "next_run_at": _fmt(t.next_run_at),
            "last_status": t.last_status,
        }
        for t in rows
    ]


@tool(
    name="task_result",
    description=(
        "Показать состояние запуска и доступные результаты задачи. "
        "Для старых запусков используй сохранённый task_id. Статус queued означает ожидание."
    ),
    required_permission="scheduling.task.view",
    parameters={
        "type": "object",
        "properties": {
            "task_id": {"type": "integer"},
            "job_id": {"type": "integer"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 10},
        },
        "required": ["task_id"],
    },
)
async def task_result(task_id: int, job_id: int | None = None, limit: int = 5) -> dict[str, Any]:
    from app.services.task_results import task_result as read_result

    try:
        result = await read_result(task_id, job_id=job_id, limit=limit)
    except PermissionError:
        return _task_read_error("task_read_forbidden")
    except ValueError:
        return _task_read_error("task_result_invalid")
    except Exception:
        return _task_read_error("task_read_unconfirmed")
    return result if result is not None else {"error": "Задача или запуск не найдены", "code": "task_not_found"}


@tool(
    name="task_get",
    description=(
        "Открыть сохранённое определение и состояние задачи этого workspace. Возвращает только проверенный план; "
        "используй перед разъяснением или изменением, а полный task_plan передай на preview и новой проверке прав."
    ),
    required_permission="scheduling.task.view",
    parameters={
        "type": "object",
        "properties": {"task_id": {"type": "integer", "minimum": 1}},
        "required": ["task_id"],
    },
)
async def task_get(task_id: int) -> dict[str, Any]:
    """Read a permission-filtered saved definition for in-chat follow-up."""
    from app.services.task_results import task_configuration

    try:
        result = await task_configuration(task_id)
    except PermissionError:
        return _task_read_error("task_read_forbidden")
    except ValueError:
        return _task_read_error("task_result_invalid")
    except Exception:
        return _task_read_error("task_read_unconfirmed")
    return result if result is not None else {"error": "Задача не найдена", "code": "task_not_found"}


@tool(
    name="search_plan",
    description=(
        "Подготовить ограниченный план социального поиска по запросу пользователя. "
        "Не запускает сбор и не создаёт источники; варианты остаются предложениями модели."
    ),
    required_permission="collection.source.view",
    parameters={
        "type": "object",
        "properties": {
            "goal": {"type": "string", "description": "Что пользователь хочет найти и зачем"},
            "platform": {"type": "string", "enum": ["vk", "telegram"]},
            "queries": {
                "type": "array",
                "items": {"type": "string"},
                "description": "До пяти предложенных поисковых формулировок; не утверждай, что они уже проверены API",
            },
            "source_scope": {"type": "string", "enum": ["selected", "discovery", "all"]},
            "source_ids": {"type": "array", "items": {"type": "integer"}},
            "city": {"type": "string", "description": "Необязательный географический фильтр"},
            "vk_access": {
                "type": "object",
                "description": "Необязательный закреплённый доступ: mode=api либо mode=user и credential_id",
            },
        },
        "required": ["goal", "platform", "source_scope"],
    },
)
async def search_plan(
    goal: str,
    platform: str,
    source_scope: str,
    queries: list[str] | None = None,
    source_ids: list[int] | None = None,
    city: str | None = None,
    vk_access: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and return a bounded search proposal without platform access."""
    if not isinstance(goal, str) or not goal.strip() or len(goal) > 2_000:
        return {"error": "Опишите цель поиска (до 2000 символов)", "code": "goal_invalid"}
    if platform not in {"vk", "telegram"}:
        return {"error": "Пока доступны только VK и Telegram", "code": "platform_unsupported"}
    if source_scope not in {"selected", "discovery", "all"}:
        return {"error": "Укажите selected, discovery или all", "code": "source_scope_invalid"}
    ids = source_ids or []
    if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in ids):
        return {
            "error": "Идентификаторы источников должны быть положительными целыми числами",
            "code": "source_ids_invalid",
        }
    if source_scope == "selected" and not ids:
        return {"error": "Для selected укажите хотя бы один source_id", "code": "sources_required"}
    if source_scope != "selected" and ids:
        return {"error": "source_ids допустимы только для selected", "code": "source_ids_unexpected"}
    if queries is None:
        queries = []
    if (
        not isinstance(queries, list)
        or len(queries) > 5
        or any(not isinstance(query, str) or not query.strip() or len(query.strip()) > 200 for query in queries)
    ):
        return {"error": "Укажите не более пяти непустых запросов длиной до 200 символов", "code": "queries_invalid"}
    if city is not None and (not isinstance(city, str) or not city.strip() or len(city.strip()) > 120):
        return {"error": "Некорректное название города", "code": "city_invalid"}
    if vk_access is not None:
        from app.services.social.vk_access import VKSelectionError, parse_vk_selection

        try:
            vk_access = parse_vk_selection(vk_access).to_dict()
        except (VKSelectionError, TypeError, AttributeError):
            return {"error": "Некорректный выбор подключения ВКонтакте", "code": "vk_access_selection_invalid"}
    from app.services.collection.entitlement_policy import preview_entitlements

    entitlement_preview = _json_preview(
        await preview_entitlements(
            {
                "task_plan": {
                    "platforms": [platform],
                    "source_scope": source_scope,
                    "source_ids": ids,
                    "collection": {"queries": queries},
                },
                "collection": {"queries": queries},
            }
        )
    )
    vk_access_preview = None
    telegram_access_preview = None
    if platform == "vk":
        from app.services.social.vk_task_access import preview_vk_access

        preview_plan = {
            "version": 1,
            "goal": goal.strip(),
            "platforms": [platform],
            "source_scope": source_scope,
            "source_ids": ids,
            "collection": {"queries": queries},
            "window": {"type": "rolling", "days": 1},
            "trigger": {"type": "once"},
        }
        if vk_access is not None:
            preview_plan["vk_access"] = vk_access
        vk_access_preview = await preview_vk_access(preview_plan)
    elif platform == "telegram":
        from app.core.permissions import get_current_user
        from app.core.tenant_context import current_tenant_id
        from app.services.social.telegram_runtime import telegram_connection_catalog

        actor_id = getattr(get_current_user(), "id", None)
        tenant_id = current_tenant_id()
        if isinstance(actor_id, int) and actor_id > 0 and isinstance(tenant_id, int) and tenant_id > 0:
            telegram_access_preview = await telegram_connection_catalog(tenant_id=tenant_id, actor_id=actor_id)
    return {
        "entitlements": entitlement_preview,
        "vk_access": vk_access_preview,
        **({"telegram_access": telegram_access_preview} if telegram_access_preview is not None else {}),
        "status": "proposal",
        "goal": goal.strip(),
        "platform": platform,
        "queries": list(dict.fromkeys(query.strip() for query in queries)),
        "source_scope": source_scope,
        "source_ids": ids,
        "city": city.strip() if city else None,
        "execution": "not_started",
        "note": (
            "Формулировки предложены моделью; доступность и фактический охват "
            "подтверждаются только запуском через API."
        ),
    }


@tool(
    name="task_vk_connections",
    description="Показать мои подключения ВКонтакте, режимы доступа, scopes и состояние без секретов.",
    required_permission="scheduling.task.view",
    parameters={"type": "object", "properties": {}, "required": []},
)
async def task_vk_connections() -> dict[str, Any]:
    """Discover caller-owned choices before constructing a pinned task plan."""
    from app.core.permissions import get_current_user
    from app.core.tenant_context import current_tenant_id
    from app.services.social.vk_connections import connection_catalog

    actor_id = getattr(get_current_user(), "id", None)
    tenant_id = current_tenant_id()
    if type(actor_id) is not int or type(tenant_id) is not int:
        return {"error": "Нужен активный участник рабочего пространства", "code": "vk_access_unavailable"}
    try:
        return await connection_catalog(tenant_id=tenant_id, actor_id=actor_id)
    except PermissionError:
        return {"error": "Нет доступа к подключениям ВКонтакте", "code": "vk_access_unavailable"}


@tool(
    name="task_telegram_connections",
    description="Показать активные подключения Telegram в рабочем пространстве (метаданные без секретов).",
    required_permission="scheduling.task.view",
    parameters={"type": "object", "properties": {}, "required": []},
)
async def task_telegram_connections() -> dict[str, Any]:
    """Discover active workspace Telegram grants before constructing a Telegram monitoring task."""
    from app.core.permissions import get_current_user
    from app.core.tenant_context import current_tenant_id
    from app.services.social.connector_authorizations import AuthorizationUnavailable
    from app.services.social.telegram_runtime import telegram_connection_catalog

    actor_id = getattr(get_current_user(), "id", None)
    tenant_id = current_tenant_id()
    if type(actor_id) is not int or type(tenant_id) is not int:
        return {"error": "Нужен активный участник рабочего пространства", "code": "telegram_access_unavailable"}
    try:
        return await telegram_connection_catalog(tenant_id=tenant_id, actor_id=actor_id)
    except (PermissionError, AuthorizationUnavailable):
        return {"error": "Нет доступа к подключениям Telegram", "code": "telegram_access_unavailable"}


@tool(
    name="task_vk_search_categories",
    description="Показать заявленные категории поиска ВКонтакте (люди, видео и другие) и их статус доступности.",
    required_permission="scheduling.task.view",
    parameters={"type": "object", "properties": {}, "required": []},
)
async def task_vk_search_categories() -> dict[str, Any]:
    """Share the category registry; execution stays gated by Q-5 evidence.

    Read-only catalog, identical to the other surfaces. Never present a
    `mocked` category as available: it is contract-tested only until Q-5
    records method/profile evidence.
    """
    from app.services.collection.search_categories import category_catalog

    return {"categories": category_catalog(), "gate": "docs/audit/q/q-5.md"}


@tool(
    name="task_plan",
    description=(
        "Проверить и показать полный план социальной задачи без сохранения или запуска. "
        "Используй перед разовым поиском либо созданием расписания."
    ),
    required_permission="scheduling.task.create",
    parameters={
        "type": "object",
        "properties": {
            "plan": {
                "type": "object",
                "description": (
                    "version, goal, platforms, source_scope, source_ids, collection, "
                    "vk_access {mode: api|user, credential_id?}, "
                    "window {type: since|fixed|rolling, start, end, days}, scenario_id, "
                    "trigger {type: once|schedule, cron, timezone}"
                ),
            }
        },
        "required": ["plan"],
    },
)
async def task_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Pure validation/preview; the shared plan parser also serves other surfaces."""
    from app.services.task_plans import parse_task_plan, task_plan_block

    try:
        parsed = parse_task_plan(plan)
    except (TypeError, ValueError) as error:
        return {"error": str(error), "code": "task_plan_invalid"}
    # Verify workspace-owned references before returning a preview as usable.
    from app.models import AgentScenario, Source

    normalized = task_plan_block(parsed)
    source_ids = normalized.get("source_ids") or []
    if source_ids:
        found = await Source.objects.select_related("platform").filter(id__in=source_ids, is_active=True)
        found_ids = {source.id for source in found}
        missing = sorted(set(source_ids) - found_ids)
        if missing:
            return {"error": "Один или несколько источников не найдены или отключены", "code": "source_unavailable"}
        from app.utils.enum_helpers import get_enum_value

        platforms = {get_enum_value(getattr(source.platform, "platform_type", None)) for source in found}
        requested = set(normalized.get("platforms") or [])
        if not platforms.issubset(requested):
            return {"error": "Платформа выбранного источника не входит в план", "code": "source_platform_mismatch"}
    scenario_id = normalized.get("scenario_id")
    if scenario_id is not None:
        scenario = await AgentScenario.objects.get(id=scenario_id)
        if scenario is None or not scenario.is_active:
            return {"error": "Сценарий не найден или отключён в этом workspace", "code": "scenario_unavailable"}
    from app.services.collection.entitlement_policy import preview_entitlements

    entitlements = _json_preview(
        await preview_entitlements({"task_plan": normalized, "collection": normalized.get("collection", {})})
    )
    plan_platforms = set(normalized.get("platforms") or [])
    vk_access_preview = None
    telegram_access_preview = None
    if "vk" in plan_platforms:
        from app.services.social.vk_task_access import preview_vk_access

        vk_access_preview = await preview_vk_access(normalized)
    if "telegram" in plan_platforms:
        from app.core.permissions import get_current_user
        from app.core.tenant_context import current_tenant_id
        from app.services.social.telegram_runtime import telegram_connection_catalog

        actor_id = getattr(get_current_user(), "id", None)
        tenant_id = current_tenant_id()
        if isinstance(actor_id, int) and actor_id > 0 and isinstance(tenant_id, int) and tenant_id > 0:
            telegram_access_preview = await telegram_connection_catalog(tenant_id=tenant_id, actor_id=actor_id)
    return {
        "status": "validated_preview",
        "plan": normalized,
        "writes": False,
        "run_created": False,
        "entitlements": entitlements,
        "vk_access": vk_access_preview,
        **({"telegram_access": telegram_access_preview} if telegram_access_preview is not None else {}),
    }


@tool(
    name="task_digest_send",
    description="Отправить уже сформированный дайджест выбранного запуска после подтверждения. Повтор использует квитанции частей.",
    confirm=True,
    required_permission="notifications.digest_run.create",
    parameters={
        "type": "object",
        "properties": {"task_id": {"type": "integer", "minimum": 1}, "job_id": {"type": "integer", "minimum": 1}},
        "required": ["task_id", "job_id"],
        "additionalProperties": False,
    },
)
async def task_digest_send(task_id: int, job_id: int) -> dict[str, Any]:
    from app.services.task_digest_delivery import send_task_digest

    try:
        return await send_task_digest(task_id, job_id)
    except PermissionError:
        return {"error": "Report delivery is not permitted.", "code": "task_digest_forbidden"}
    except Exception:
        return {
            "error": "Inspect the retained delivery receipts before retrying.",
            "code": "task_digest_requires_review",
        }
