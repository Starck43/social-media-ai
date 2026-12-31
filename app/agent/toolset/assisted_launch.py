"""Agent-side resource handoff (T08) and linked launch confirmation adapter (T09).

Runtime capability discovery reads the canonical operation catalog and source
eligibility services dynamically so later provider/device adapters extend
capability data without rewriting chat prompts or confirmation logic.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from typing import Any
from uuid import uuid4

from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.permissions import get_current_user, has_permission
from app.core.pii import decrypt_pii
from app.integrations.catalog import PROVIDERS
from app.integrations.catalog.task_capabilities import (
    CAPABILITIES,
    OPERATION_SPECS,
    Capability,
    Direction,
    OperationSpec,
    ResourceKind,
    TaskKind,
    operation_ports,
    operation_spec,
    task_operations,
)
from app.models.planner import TaskRun
from app.services.connections.visibility import hidden_for_user, hidden_providers
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from app.services.planner.canonical_tasks import task_service
from app.services.planner.dependencies import dependency_service
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.services.task_editor_drafts import read_draft
from app.services.task_execution_plans import execution_plan_service, validate_plan_payer
from app.services.task_parameters import plan_requires_paid_model
from app.services.task_run_admission import TaskRunAdmissionError, authorize_task_run, validate_admissible_plan
from app.services.task_run_prerequisites import (
    SKIPS,
    WAITING,
    activation_for,
    activation_service,
    assess,
    linked,
)
from app.services.task_source_eligibility import eligible_operation_resources, eligible_sources
from app.types import ActionType

LAUNCH_OPERATIONS = ("activate", "pause", "retry", "cancel")

# Button action phrases MUST stay <= 32 chars including the 12-hex review code
# (`quick_replies.MAX_CONFIRMATION_LABEL = 32`) so the replay-proof code is never truncated.
_LAUNCH_BUTTON_ACTIONS = {
    "activate": "запуск",
    "pause": "пауза запуска",
    "retry": "повтор запуска",
    "cancel": "отмена запуска",
}
_LAUNCH_HEADINGS = {
    "activate": "Включение разового запуска по условиям",
    "pause": "Приостановка ожидания запуска по условиям",
    "retry": "Возобновление запуска по условиям",
    "cancel": "Отмена запуска по условиям",
}
_LAUNCH_DONE_LINES = {
    "activate": "Запуск по условиям подтверждён",
    "pause": "Ожидание запуска приостановлено",
    "retry": "Запуск по условиям возобновлён",
    "cancel": "Запуск по условиям отменён",
}
_REASON_LABELS = {
    "activation_required": "требуется отдельное подтверждение запуска",
    "activation_changed": "задача или план изменились — проверьте актуальную версию",
    "approval_pending": "ждём решения по предыдущей задаче",
    "approval_denied": "согласование отклонено — ветка будет пропущена",
    "branch_not_taken": "выбрана другая ветка — запуск будет пропущен",
    "prerequisite_pending": "ждём завершения предыдущих задач",
    "prerequisite_unavailable": "предыдущая задача или её результат недоступны",
    "result_required": "не выбран конкретный результат предыдущей задачи",
    "predecessor_failed": "предыдущий запуск завершился с ошибкой",
    "predecessor_cancelled": "предыдущая задача отменена",
    "predecessor_partial": "предыдущая задача выполнена частично",
    "task_paused": "задача приостановлена",
    "task_closed": "задача закрыта",
    "run_denied": "нет права запуска этой задачи",
    "plan_required": "не сохранён план выполнения",
    "payer_consent_required": "для платной модели не подтверждена оплата со своего аккаунта",
    "payer_unavailable": "оплата модели сейчас недоступна",
    "resource_unavailable": "обязательный источник недоступен или доступ отозван",
    "reauth_required": "требуется повторно подключить аккаунт",
    "reauthorization_required": "требуется повторно подтвердить доступ к источнику",
    "missing_required_source": "не подключён или не выбран обязательный источник",
    "unsupported_operation": "операция не поддерживается для запуска",
    "active_run": "у задачи уже идёт активный запуск",
    "ready": "условия выполнены, задача готова к запуску",
    "paused": "ожидание приостановлено",
    "cancelled": "запуск отменён",
    "done": "запуск завершён",
    "running": "задача выполняется",
    "pending": "задача в очереди",
    "failed": "предыдущий запуск завершился с ошибкой",
    "unknown": "исход предыдущего запуска требует проверки",
}

# Allowlisted connection card anchors matching `CONNECTION_HANDOFF_PROMPT_SECTION`.
_PROVIDER_ANCHORS: Mapping[str, str] = {
    "vk": "vk",
    "telegram": "telegram",
    "mailru_mail": "email",
    "yandex_mail": "email",
    "gmail": "email",
    "custom_mail": "email",
    "yandex_disk": "yandex_disk",
    "mailru_cloud": "mailru_cloud",
    "google_calendar": "google_calendar",
    "yandex_calendar": "yandex_calendar",
    "onec": "onec",
    "bitrix24": "bitrix24",
    "slack": "slack",
    "local_gateway": "local_gateway",
}


@dataclass(frozen=True)
class HandoffTarget:
    """Data-driven UI handoff target for one admitted operation or resource kind."""

    automation_step: str
    label: str
    editor_control_selector: str | None = None
    kind: str = "task_automation_handoff"


# Extensible handoff mapping. T12/T13 may register additional targets or rely on
# resource-kind defaults without changing chat prompts or confirmation logic.
OPERATION_HANDOFF_TARGETS: dict[str, HandoffTarget] = {
    "disk.list_folder": HandoffTarget(
        automation_step="documents",
        label="Настроить папку диска",
        editor_control_selector='[data-task-resource-open="disk.list_folder"]',
        kind="t08_task_resource_picker",
    ),
    "mail.read_headers": HandoffTarget(
        automation_step="mail",
        label="Настроить почту задачи",
    ),
    "crm.read": HandoffTarget(
        automation_step="crm",
        label="Настроить подключение CRM",
    ),
    "social.collect": HandoffTarget(
        automation_step="sources",
        label="Настроить источники задачи",
    ),
    "social.cached": HandoffTarget(
        automation_step="sources",
        label="Настроить источники задачи",
    ),
}

_RESOURCE_KIND_DEFAULT_TARGETS: Mapping[ResourceKind, HandoffTarget] = {
    ResourceKind.DISK_FOLDER: OPERATION_HANDOFF_TARGETS["disk.list_folder"],
    ResourceKind.MAIL_FOLDER: OPERATION_HANDOFF_TARGETS["mail.read_headers"],
    ResourceKind.CRM: OPERATION_HANDOFF_TARGETS["crm.read"],
    ResourceKind.SOCIAL_SOURCE: OPERATION_HANDOFF_TARGETS["social.collect"],
}

_TASK_TYPE_TO_KIND: Mapping[str, TaskKind] = {kind.value: kind for kind in TaskKind}
_SAFE_SLUG_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")


def _literal(text: str) -> str:
    fence = "`"
    while fence in text:
        fence += "`"
    return f"{fence} {text} {fence}"


def _plan_digest(raw_plan: dict[str, Any]) -> str:
    encoded = json.dumps(raw_plan, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return sha256(encoded.encode()).hexdigest()[:16]


def _reason_text(code: str) -> str:
    return _REASON_LABELS.get(code, "проверьте условия и настройки задачи")


def _admitted_operations(
    *,
    operation_specs: Mapping[str, OperationSpec] | None = None,
) -> list[dict[str, Any]]:
    """Read admitted operations dynamically from the catalog at call time."""
    specs = OPERATION_SPECS if operation_specs is None else operation_specs
    items: list[dict[str, Any]] = []
    for name, spec in specs.items():
        items.append(
            {
                "operation": name,
                "task_kinds": [kind.value for kind in spec.task_kinds],
                "requires_connection": spec.requires_connection,
                "required_inputs": [
                    {
                        "name": port.name,
                        "resource_kind": port.resource_kind.value,
                        "direction": port.direction.value,
                    }
                    for port in spec.required_inputs
                ],
                "permitted_directions": [direction.value for direction in spec.permitted_directions],
            }
        )
    return items


def _resolve_handoff_target(
    spec: OperationSpec,
    *,
    missing_kinds: set[ResourceKind] | None = None,
) -> HandoffTarget | None:
    if spec.operation in OPERATION_HANDOFF_TARGETS:
        return OPERATION_HANDOFF_TARGETS[spec.operation]
    candidate_kinds = missing_kinds or {port.resource_kind for port in spec.required_inputs}
    for kind in candidate_kinds:
        if kind in _RESOURCE_KIND_DEFAULT_TARGETS:
            return _RESOURCE_KIND_DEFAULT_TARGETS[kind]
    return None


def _connection_links_for_operation(
    operation: str,
    *,
    direction: Direction = Direction.READ,
    hidden: frozenset[str] = frozenset(),
    task_kind: TaskKind | None = None,
    capabilities: Mapping[str, Capability] | None = None,
    operation_specs: Mapping[str, OperationSpec] | None = None,
) -> list[dict[str, str]]:
    ports = operation_ports(
        operation,
        direction,
        task_kind=task_kind,
        capabilities=capabilities,
        operation_specs=operation_specs,
    )
    links: list[dict[str, str]] = []
    seen: set[str] = set()
    for _, cap, _ in ports:
        anchor = _PROVIDER_ANCHORS.get(cap.provider)
        if not anchor or anchor in seen or cap.provider in hidden:
            continue
        seen.add(anchor)
        provider_info = PROVIDERS.get(cap.provider)
        label = provider_info.label if provider_info is not None else cap.provider
        url = f"/web/settings?tab=connections#conn-ws-{anchor}"
        links.append(
            {
                "provider": cap.provider,
                "anchor": anchor,
                "label": label,
                "url": url,
                "markdown_link": f"[Открыть {label}]({url})",
            }
        )
    return links


def _build_resource_handoff(
    *,
    task_id: int | None,
    spec: OperationSpec,
    can_edit_task: bool,
    hidden: frozenset[str],
    missing_kinds: set[ResourceKind] | None = None,
    capabilities: Mapping[str, Capability] | None = None,
    operation_specs: Mapping[str, OperationSpec] | None = None,
) -> dict[str, Any] | None:
    """Build a strictly server-validated T08/connection handoff without granting access."""
    if not spec.requires_connection and not spec.required_inputs:
        return None
    target = _resolve_handoff_target(spec, missing_kinds=missing_kinds)
    connection_links = _connection_links_for_operation(
        spec.operation,
        hidden=hidden,
        capabilities=capabilities,
        operation_specs=operation_specs,
    )
    handoff: dict[str, Any] = {
        "kind": target.kind if target is not None else "connection_settings_handoff",
        "operation": spec.operation,
        "preserves_draft": True,
        "grants_access": False,
        "launches_task": False,
        "requires_separate_launch_consent": True,
        "connection_links": connection_links,
    }
    if task_id is not None and can_edit_task and target is not None:
        recovery_url = f"/web/tasks/{task_id}/automation?step={target.automation_step}"
        handoff.update(
            {
                "task_id": task_id,
                "recovery_url": recovery_url,
                "editor_control_selector": target.editor_control_selector,
                "markdown_link": f"[{target.label}]({recovery_url})",
            }
        )
    elif connection_links:
        handoff["markdown_link"] = connection_links[0]["markdown_link"]
    else:
        handoff["recovery_url"] = "/web/settings?tab=connections"
        handoff["markdown_link"] = "[Мои подключения](/web/settings?tab=connections)"
    return handoff


def _infer_task_kind(draft: dict[str, Any] | None, stored_plan: dict[str, Any] | None) -> TaskKind | None:
    if isinstance(draft, dict):
        raw_type = draft.get("task_type")
        if isinstance(raw_type, str) and raw_type in _TASK_TYPE_TO_KIND:
            return _TASK_TYPE_TO_KIND[raw_type]
    if isinstance(stored_plan, dict):
        steps = stored_plan.get("steps") or []
        for step in steps:
            if not isinstance(step, dict):
                continue
            op = step.get("operation")
            if isinstance(op, str):
                spec = operation_spec(op)
                if spec is not None and spec.task_kinds:
                    return spec.task_kinds[0]
    return None


def _resource_operations(stored_plan, operation_specs=None) -> list[str]:
    """A resource error may concern any connected step, regardless of plan order."""
    operations = []
    for step in stored_plan.get("steps") or []:
        name = step.get("operation") if isinstance(step, dict) else None
        if not isinstance(name, str) or name in operations:
            continue
        spec = operation_spec(name, operation_specs=operation_specs)
        if spec is not None and spec.requires_connection:
            operations.append(name)
    return operations


def _task_resource_settings(task_id: int) -> dict[str, Any]:
    url = f"/web/tasks/{task_id}/automation"
    return {
        "kind": "task_automation_handoff",
        "task_id": task_id,
        "recovery_url": url,
        "markdown_link": f"[Проверить ресурсы задачи]({url})",
        "preserves_draft": True,
        "grants_access": False,
        "launches_task": False,
        "requires_separate_launch_consent": True,
    }


def _infer_operation(
    draft: dict[str, Any] | None,
    stored_plan: dict[str, Any] | None,
    *,
    task_kind: TaskKind | None,
    operation_specs: Mapping[str, OperationSpec] | None = None,
) -> str | None:
    if isinstance(stored_plan, dict):
        operations = _resource_operations(stored_plan, operation_specs)
        if operations:
            return operations[0] if len(operations) == 1 else None
        for step in stored_plan.get("steps") or []:
            if isinstance(step, dict) and isinstance(step.get("operation"), str):
                return step["operation"]
    if task_kind is not None:
        ops = task_operations(task_kind, operation_specs=operation_specs)
        if ops:
            return ops[0].operation
    return None


async def task_resource_handoff(
    task_id: int | None = None,
    operation: str | None = None,
    task_kind: str | None = None,
    direction: str = "read",
) -> dict[str, Any]:
    """Explain missing required resources and return the T08 picker handoff (read-only).

    Never creates connections, never grants folder/account permissions, never mutates
    drafts, and never launches or arms a task.
    """
    return await _inspect_resource_handoff(
        task_id=task_id,
        operation=operation,
        task_kind=task_kind,
        direction=direction,
        operation_specs=OPERATION_SPECS,
        capabilities=CAPABILITIES,
    )


async def _inspect_resource_handoff(
    *,
    task_id: int | None = None,
    operation: str | None = None,
    task_kind: str | None = None,
    direction: str = "read",
    operation_specs: Mapping[str, OperationSpec] | None = None,
    capabilities: Mapping[str, Capability] | None = None,
) -> dict[str, Any]:
    if direction not in {Direction.READ.value, Direction.WRITE.value}:
        return {"error": "Invalid direction", "code": "unsupported_direction"}
    parsed_direction = Direction(direction)

    parsed_kind: TaskKind | None = None
    if task_kind is not None:
        if task_kind not in _TASK_TYPE_TO_KIND:
            return {
                "supported": False,
                "readiness": "unsupported_task_kind",
                "code": "unsupported_task_kind",
                "remedy": "Указан неподдерживаемый тип задачи.",
                "handoff": None,
                "grants_access": False,
                "launches_task": False,
                "admitted_operations": _admitted_operations(operation_specs=operation_specs),
            }
        parsed_kind = _TASK_TYPE_TO_KIND[task_kind]

    if operation is not None and (not isinstance(operation, str) or not _SAFE_SLUG_RE.fullmatch(operation)):
        return {
            "supported": False,
            "readiness": "unsupported_operation",
            "code": "unsupported_operation",
            "remedy": "Операция не поддерживается.",
            "handoff": None,
            "grants_access": False,
            "launches_task": False,
            "admitted_operations": _admitted_operations(operation_specs=operation_specs),
        }

    task_info: dict[str, Any] | None = None
    draft: dict[str, Any] | None = None
    stored_plan: dict[str, Any] | None = None
    can_edit_task = False
    resource_operations = []
    resource_error = None

    if task_id is not None:
        if type(task_id) is not int or task_id < 1 or task_id > 2**31 - 1:
            return {"error": "Invalid task anchor", "code": "invalid_task_anchor"}
        try:
            async with async_session_maker() as session:
                identity = await task_service.action_actor(session, ActionType.UPDATE)
                actor = get_current_user()
                if not has_permission(actor, "plannertask", ActionType.VIEW):
                    return {"error": "Permission denied", "code": "work_task_denied"}
                task = await task_service._task(session, task_id, identity)
                if task.status in {"done", "cancelled"}:
                    return {
                        "error": "Closed task cannot change resources",
                        "code": "task_closed",
                        "task_id": task.id,
                        "handoff": None,
                        "grants_access": False,
                        "launches_task": False,
                    }
                can_edit_task = task.owner_user_id == identity[1] and task.recurrence_source == "planner"
                stored = await execution_plan_service._revision(session, task)
                if stored is not None and can_edit_task:
                    definition = json.loads(decrypt_pii(stored.definition_encrypted))
                    stored_plan = definition.get("plan") if isinstance(definition, dict) else None
                    if operation is None and parsed_direction == Direction.READ and isinstance(stored_plan, dict):
                        resource_operations = _resource_operations(stored_plan, operation_specs)
                        if len(resource_operations) > 1:
                            try:
                                await execution_plan_service.load_for_admission(
                                    task.id, stored.revision, session=session
                                )
                            except ExecutionPlanError as exc:
                                resource_error = str(exc) or "resource_unavailable"
                task_info = {
                    "task_id": task.id,
                    "title": task.title_encrypted,
                    "version": task.version,
                    "status": task.status,
                    "plan_revision": stored.revision if stored is not None else None,
                    "can_edit_resources": can_edit_task,
                }
        except PlannerUnavailable:
            return {"error": "Work task unavailable", "code": "work_task_unavailable"}
        except PermissionError:
            return {"error": "Permission denied", "code": "work_task_denied"}
        if not can_edit_task:
            return {
                "error": "Only the task owner can change task resource connections",
                "code": "task_update_denied",
                "task": task_info,
                "handoff": None,
                "grants_access": False,
                "launches_task": False,
            }
        draft = await read_draft(task_id)
        if len(resource_operations) > 1:
            # Admission exposes a plan-wide failure code, not a failed step.
            return {
                "supported": True,
                "task": task_info,
                "draft_preserved": True,
                "has_editor_draft": bool(draft),
                "readiness": resource_error or "select_operation",
                "next_action": "review_resources" if resource_error else "select_operation",
                "remedy": (
                    f"{_reason_text(resource_error)}. Проверьте выбранные ресурсы задачи."
                    if resource_error
                    else "В плане несколько операций. Уточните, какой ресурс нужно настроить."
                ),
                "operations": resource_operations,
                "handoff": _task_resource_settings(task_id),
                "grants_access": False,
                "launches_task": False,
                "requires_separate_launch_consent": True,
            }

    if parsed_kind is None and operation is None:
        parsed_kind = _infer_task_kind(draft, stored_plan)

    effective_operation = operation or _infer_operation(
        draft, stored_plan, task_kind=parsed_kind, operation_specs=operation_specs
    )

    if effective_operation is None:
        if parsed_kind is not None:
            try:
                summary = await eligible_sources(parsed_kind.value)
            except PermissionError:
                return {"error": "Permission denied", "code": "work_task_denied"}
            except (ValueError, PlannerUnavailable):
                return {"error": "Unable to inspect task sources", "code": "work_task_invalid_request"}
            return {
                "supported": True,
                "task": task_info,
                "task_kind": parsed_kind.value,
                "draft_preserved": True,
                "has_editor_draft": bool(draft),
                "readiness": summary["readiness"],
                "next_action": summary["next_action"],
                "remedy": summary["remedy"],
                "operations": summary["operations"],
                "admitted_operations": _admitted_operations(operation_specs=operation_specs),
                "handoff": None,
                "grants_access": False,
                "launches_task": False,
                "requires_separate_launch_consent": True,
            }
        return {
            "supported": True,
            "task": task_info,
            "draft_preserved": True,
            "has_editor_draft": bool(draft),
            "readiness": "select_operation",
            "next_action": "select_operation",
            "remedy": "Уточните операцию или тип задачи, чтобы проверить нужные ресурсы.",
            "admitted_operations": _admitted_operations(operation_specs=operation_specs),
            "handoff": None,
            "grants_access": False,
            "launches_task": False,
            "requires_separate_launch_consent": True,
        }

    spec = operation_spec(effective_operation, operation_specs=operation_specs)
    try:
        discovery = await eligible_operation_resources(
            effective_operation,
            task_kind=parsed_kind.value if parsed_kind is not None else None,
            direction=parsed_direction,
            operation_specs=operation_specs,
        )
    except PermissionError:
        return {"error": "Permission denied", "code": "work_task_denied"}
    except (ValueError, PlannerUnavailable):
        return {"error": "Invalid resource inspection request", "code": "work_task_invalid_request"}

    if spec is None or discovery["readiness"] in {"unsupported_operation", "read_only"}:
        return {
            "supported": False,
            "operation": effective_operation,
            "direction": parsed_direction.value,
            "task": task_info,
            "draft_preserved": True,
            "readiness": discovery["readiness"],
            "next_action": discovery["next_action"],
            "remedy": discovery["remedy"],
            "admitted_operations": _admitted_operations(operation_specs=operation_specs),
            "handoff": None,
            "grants_access": False,
            "launches_task": False,
            "requires_separate_launch_consent": True,
        }

    available_kinds = {item.get("resource_kind") for item in discovery.get("sources", [])}
    missing_inputs: list[dict[str, Any]] = []
    missing_kinds: set[ResourceKind] = set()
    for port in spec.required_inputs:
        if port.resource_kind.value not in available_kinds:
            missing_kinds.add(port.resource_kind)
            missing_inputs.append(
                {
                    "name": port.name,
                    "resource_kind": port.resource_kind.value,
                    "direction": port.direction.value,
                    "remedy": discovery.get("remedy") or "Подключите и выберите обязательный ресурс.",
                }
            )

    bound_for_task = bool(
        isinstance(stored_plan, dict)
        and any(
            isinstance(step, dict) and step.get("operation") == spec.operation and step.get("bindings")
            for step in (stored_plan.get("steps") or [])
        )
    )
    if not missing_inputs and spec.required_inputs and task_id is not None and not bound_for_task:
        for port in spec.required_inputs:
            missing_kinds.add(port.resource_kind)
            missing_inputs.append(
                {
                    "name": port.name,
                    "resource_kind": port.resource_kind.value,
                    "direction": port.direction.value,
                    "remedy": "Выберите доступный ресурс в настройках задачи и сохраните план.",
                }
            )

    handoff = _build_resource_handoff(
        task_id=task_id,
        spec=spec,
        can_edit_task=can_edit_task,
        hidden=await hidden_for_user(get_current_user()),
        missing_kinds=missing_kinds or None,
        capabilities=capabilities,
        operation_specs=operation_specs,
    )

    return {
        "supported": True,
        "operation": spec.operation,
        "direction": parsed_direction.value,
        "task": task_info,
        "draft_preserved": True,
        "has_editor_draft": bool(draft),
        "readiness": discovery["readiness"],
        "next_action": discovery["next_action"],
        "remedy": discovery["remedy"],
        "required_inputs": discovery["required_inputs"],
        "missing_resources": missing_inputs,
        "available_sources_count": len(discovery.get("sources") or []),
        "available_sources": [
            {
                "label": item.get("disk_name") or item.get("label"),
                "provider": item.get("provider"),
                "resource_kind": item.get("resource_kind"),
                "direction": item.get("direction"),
                "selected": False,
            }
            for item in (discovery.get("sources") or [])[:20]
        ],
        "truncated": bool(discovery.get("truncated", False)),
        "handoff": handoff,
        "grants_access": False,
        "launches_task": False,
        "requires_separate_launch_consent": True,
    }


def _describe_bindings(plan) -> list[dict[str, Any]]:
    described: list[dict[str, Any]] = []
    for binding in plan.bindings:
        cap = CAPABILITIES.get(binding.capability)
        described.append(
            {
                "name": binding.name,
                "capability": binding.capability,
                "provider": cap.provider if cap is not None else None,
                "resource_kind": cap.kind.value if cap is not None else None,
                "direction": cap.direction.value if cap is not None else None,
                "resource_id": binding.resource_id,
                "path": binding.path,
            }
        )
    return described


def _describe_effects(plan, *, operation: str, is_linked: bool) -> dict[str, Any]:
    operations = [step.operation for step in plan.steps]
    directions = sorted(
        {
            direction.value
            for op in operations
            for spec in (operation_spec(op),)
            if spec is not None
            for direction in spec.permitted_directions
        }
    )
    scheduled = plan.trigger.type == "schedule"
    if operation in {"pause", "cancel"}:
        summary = "Ожидание запуска остановится; ранее выполненные задачи и результаты сохранятся."
    elif is_linked and scheduled:
        summary = (
            "После подтверждения задача активируется на один запуск после выполнения условий и срока по расписанию."
        )
    elif is_linked:
        summary = "После подтверждения задача активируется на один запуск после выполнения условий."
    elif scheduled:
        summary = "Одиночная задача с расписанием — используется стандартный поток публикации/запуска."
    else:
        summary = (
            "Одиночная задача — используется стандартный поток work_task_preview / work_task_publish / work_task_run."
        )
    return {
        "operations": operations,
        "directions": directions or ["read"],
        "read_only": directions == ["read"] or not directions,
        "scheduled": scheduled,
        "dry_run": bool(plan.dry_run),
        "linked_activation": is_linked,
        "summary": summary,
    }


def _describe_cost(plan, *, payer_ready: bool, payer_blocker: str | None) -> dict[str, Any]:
    paid = plan_requires_paid_model(plan) and not plan.dry_run
    if not paid:
        return {
            "payer_required": False,
            "pay_with_own_account": False,
            "payer_ready": True,
            "blocker": None,
            "summary": "Без платной модели (расход модели 0).",
        }
    if payer_ready:
        return {
            "payer_required": True,
            "pay_with_own_account": bool(plan.pay_with_own_account),
            "payer_ready": True,
            "blocker": None,
            "summary": "Платная модель: оплата со своего аккаунта подтверждена в плане.",
        }
    return {
        "payer_required": True,
        "pay_with_own_account": bool(plan.pay_with_own_account),
        "payer_ready": False,
        "blocker": payer_blocker or "payer_consent_required",
        "summary": _reason_text(payer_blocker or "payer_consent_required"),
    }


async def _inspect_launch(
    session,
    task_id: int,
    operation: str,
) -> dict[str, Any]:
    """Compute exact revisions, inputs, effects, cost, blockers and T09 readiness."""
    identity = await task_service.action_actor(session, ActionType.VIEW)
    task = await task_service._task(session, task_id, identity)
    is_linked = await linked(session, task)
    is_owner = task.owner_user_id == identity[1]
    actor = get_current_user()
    can_run = bool(
        task_service.action_allowed(identity, ActionType.UPDATE)
        and has_permission(actor, "plannertask", ActionType.UPDATE)
        and await task_service.can_run(session, task, identity)
    )
    can_edit_task = is_owner and task.status not in {"done", "cancelled"} and task.recurrence_source == "planner"
    stored = await execution_plan_service._revision(session, task)
    active = await activation_for(session, task)
    activation_card = await activation_service.for_card(session, task, identity) if is_linked else None
    draft = await read_draft(task_id) if can_edit_task else None

    blockers: list[dict[str, str]] = []
    waiting_on: list[dict[str, Any]] = []
    seen_blockers: set[str] = set()

    def add_blocker(code: str, detail: str | None = None) -> None:
        if code in seen_blockers:
            return
        seen_blockers.add(code)
        blockers.append({"code": code, "message": detail or _reason_text(code)})

    if task.status in {"done", "cancelled"}:
        add_blocker("task_closed")
    if task.paused_at is not None and operation in {"activate", "retry"}:
        add_blocker("task_paused")
    if not can_run:
        add_blocker("run_denied")

    raw_plan: dict[str, Any] | None = None
    parsed_plan = None
    plan_digest: str | None = None
    bindings_info: list[dict[str, Any]] = []
    effects_info: dict[str, Any] = {
        "operations": [],
        "directions": [],
        "read_only": True,
        "scheduled": False,
        "dry_run": False,
        "linked_activation": is_linked,
        "summary": "План выполнения не опубликован.",
    }
    cost_info: dict[str, Any] = {
        "payer_required": False,
        "pay_with_own_account": False,
        "payer_ready": True,
        "blocker": None,
        "summary": "План не опубликован — оценка стоимости недоступна.",
    }
    resource_handoff: dict[str, Any] | None = None

    if stored is None:
        add_blocker("plan_required")
        if can_edit_task:
            inferred_kind = _infer_task_kind(draft, None)
            inferred_op = _infer_operation(draft, None, task_kind=inferred_kind)
            if inferred_op is not None:
                spec = operation_spec(inferred_op)
                if spec is not None and spec.requires_connection:
                    add_blocker("missing_required_source")
                    resource_handoff = _build_resource_handoff(
                        task_id=task.id,
                        spec=spec,
                        hidden=await hidden_providers(session, identity[1]),
                        can_edit_task=True,
                    )
    else:
        definition = json.loads(decrypt_pii(stored.definition_encrypted))
        raw_plan = definition.get("plan") if isinstance(definition, dict) else None
        if isinstance(raw_plan, dict):
            plan_digest = _plan_digest(raw_plan)
            try:
                parsed_plan = parse_execution_plan(json.dumps(raw_plan))
            except ExecutionPlanError as exc:
                add_blocker(str(exc) or "invalid_execution_plan")

        if parsed_plan is not None:
            # Match execution_plan_service.get_plan: never expose owner bindings,
            # paths, or resource/connection identifiers to non-owner viewers or collaborators.
            bindings_info = _describe_bindings(parsed_plan) if is_owner else []
            effects_info = _describe_effects(parsed_plan, operation=operation, is_linked=is_linked)

            from app.services.task_run_operations import OPERATIONS as runtime_operations

            unsupported_ops = sorted({step.operation for step in parsed_plan.steps} - runtime_operations.keys())
            if unsupported_ops:
                add_blocker(
                    "unsupported_operation",
                    f"Неподдерживаемые операции для запуска: {', '.join(unsupported_ops)}.",
                )

            if is_owner or can_run:
                payer_ready = True
                payer_blocker: str | None = None
                try:
                    await validate_plan_payer(session, parsed_plan, task.owner_user_id)
                except ExecutionPlanError as exc:
                    payer_ready = False
                    payer_blocker = str(exc) or "payer_unavailable"
                    if operation in {"activate", "retry"}:
                        add_blocker(payer_blocker)
                cost_info = _describe_cost(parsed_plan, payer_ready=payer_ready, payer_blocker=payer_blocker)
            else:
                cost_info = {
                    "payer_required": plan_requires_paid_model(parsed_plan) and not parsed_plan.dry_run,
                    "pay_with_own_account": False,
                    "payer_ready": False,
                    "blocker": "run_denied",
                    "summary": "Оценка оплаты доступна только участникам с правом запуска.",
                }

            if operation in {"activate", "retry"} and (is_owner or can_run):
                try:
                    admitted = await execution_plan_service.load_for_admission(
                        task.id, stored.revision, session=session
                    )
                    validate_admissible_plan(admitted.plan)
                except (ExecutionPlanError, TaskRunAdmissionError) as exc:
                    code = getattr(exc, "code", None) or str(exc) or "resource_unavailable"
                    add_blocker(code)
                    if can_edit_task and code in {
                        "resource_unavailable",
                        "reauth_required",
                        "reauthorization_required",
                        "missing_required_source",
                        "select_resource",
                    }:
                        operations = _resource_operations(raw_plan)
                        if len(operations) > 1:
                            resource_handoff = _task_resource_settings(task.id)
                        elif operations:
                            resource_handoff = _build_resource_handoff(
                                task_id=task.id,
                                spec=operation_spec(operations[0]),
                                hidden=await hidden_providers(session, identity[1]),
                                can_edit_task=True,
                            )
                except PermissionError:
                    add_blocker("run_denied")

    prerequisites_info: list[dict[str, Any]] = []
    assessment_reason: str | None = None
    if is_linked:
        report = await dependency_service.inspect(task.id, session=session)
        for req in report.requirements:
            entry: dict[str, Any] = {
                "predecessor_id": req.predecessor_id,
                "requires": req.requires,
                "state": req.state,
            }
            if req.resolved is not None:
                entry["pin"] = req.resolved.model_dump()
            prerequisites_info.append(entry)
        decision = await assess(session, task)
        assessment_reason = decision.reason
        if operation in {"activate", "retry"}:
            if decision.reason in WAITING or decision.reason in SKIPS:
                waiting_on.append({"code": decision.reason, "message": _reason_text(decision.reason)})
            elif decision.reason != "ready":
                # Fail closed on prerequisite_unavailable, predecessor_cancelled, or any
                # non-ready/non-waiting/non-skip T09 decision.
                add_blocker(decision.reason)
            if await session.scalar(
                select(TaskRun.id)
                .where(
                    TaskRun.tenant_id == task.tenant_id,
                    TaskRun.task_id == task.id,
                    TaskRun.status.in_(("pending", "running", "unknown")),
                )
                .limit(1)
            ):
                add_blocker("active_run")
        allowed_ops = list((activation_card or {}).get("operations") or ())
        if operation not in allowed_ops:
            card_reason = (activation_card or {}).get("reason") or "activation_changed"
            if card_reason not in {"activation_required", "ready"}:
                add_blocker(card_reason)
            else:
                add_blocker(
                    "operation_not_allowed",
                    f"Действие «{operation}» сейчас недоступно (доступно: {', '.join(allowed_ops) or 'нет'}).",
                )
    else:
        allowed_ops = []

    ready_to_confirm = is_linked and not blockers and operation in allowed_ops
    return {
        "flow": "linked_activation" if is_linked else "single_task",
        "operation": operation,
        "ready_to_confirm": ready_to_confirm,
        "task_title": task.title_encrypted,
        "revisions": {
            "task_id": task.id,
            "task_version": task.version,
            "plan_revision": stored.revision if stored is not None else None,
            "plan_digest": plan_digest,
            "activation_state": active.state if active is not None else None,
            "activation_reason": (activation_card or {}).get("reason") if is_linked else None,
            "assessment_reason": assessment_reason,
            "allowed_operations": allowed_ops,
        },
        "inputs": {
            "bindings": bindings_info,
            "bindings_redacted": bool(parsed_plan is not None and parsed_plan.bindings and not is_owner),
            "prerequisites": prerequisites_info,
            "has_editor_draft": bool(draft),
        },
        "effects": effects_info,
        "cost": cost_info,
        "waiting_on": waiting_on,
        "blockers": blockers,
        "resource_handoff": resource_handoff,
        "requires_separate_launch_consent": True,
        "launches_task": False,
        "single_task_guidance": (
            None
            if is_linked
            else "Это одиночная задача без зависимостей: используйте work_task_preview, work_task_publish или work_task_run."
        ),
    }


async def task_launch_preview(task_id: int, operation: str = "activate") -> dict[str, Any]:
    """Read-only preview of exact revisions, inputs, effects, cost and blockers."""
    if type(task_id) is not int or task_id < 1 or task_id > 2**31 - 1:
        return {"error": "Invalid task anchor", "code": "invalid_task_anchor"}
    if operation not in LAUNCH_OPERATIONS:
        return {"error": "Unsupported launch operation", "code": "unsupported_operation"}
    try:
        async with async_session_maker() as session:
            return await _inspect_launch(session, task_id, operation)
    except PlannerUnavailable:
        return {"error": "Work task unavailable", "code": "work_task_unavailable"}
    except PermissionError:
        return {"error": "Permission denied", "code": "work_task_denied"}
    except (PlannerConflict, ValueError):
        return {"error": "Invalid launch preview request", "code": "work_task_invalid_request"}


class LaunchPreparationError(ValueError):
    def __init__(self, code: str, message: str, *, handoff: dict[str, Any] | None = None):
        self.code = code
        self.message = message
        self.handoff = handoff
        super().__init__(message)


async def prepare_launch_confirmation(
    *,
    task_id: int,
    operation: str,
    expected_version: int,
    expected_revision: int,
) -> dict[str, Any]:
    """Build a server-verified, actor-bound T09 launch review before staging."""
    if type(task_id) is not int or task_id < 1 or task_id > 2**31 - 1:
        raise LaunchPreparationError("invalid_task_anchor", "Укажите корректный номер задачи.")
    if operation not in LAUNCH_OPERATIONS:
        raise LaunchPreparationError("unsupported_operation", "Эта операция запуска не поддерживается.")
    if type(expected_version) is not int or expected_version < 1:
        raise LaunchPreparationError(
            "invalid_expected_version", "Сначала проверьте актуальную версию задачи через task_launch_preview."
        )
    if type(expected_revision) is not int or expected_revision < 1:
        raise LaunchPreparationError(
            "invalid_expected_revision", "Сначала проверьте актуальную версию плана через task_launch_preview."
        )

    async with async_session_maker() as session:
        # Enforce web-channel run authority before reading activation preview.
        try:
            task = await authorize_task_run(session, task_id, lock=False, member_channel="web")
        except PlannerUnavailable as exc:
            raise LaunchPreparationError("work_task_unavailable", "Задача недоступна.") from exc
        except PermissionError as exc:
            raise LaunchPreparationError("run_denied", "Нет права управлять запуском этой задачи.") from exc

        if not await linked(session, task):
            raise LaunchPreparationError(
                "single_task_flow",
                "Это одиночная задача без зависимостей. Для неё используйте стандартный запуск через work_task_run или work_task_publish.",
            )

        preview = await _inspect_launch(session, task_id, operation)
        rev = preview["revisions"]
        if rev["task_version"] != expected_version or rev["plan_revision"] != expected_revision:
            raise LaunchPreparationError(
                "activation_changed",
                "Задача или версия плана изменились. Проверьте актуальный предпросмотр и повторите запрос.",
            )

        if not preview["ready_to_confirm"]:
            first = preview["blockers"][0] if preview["blockers"] else None
            msg = first["message"] if first else "Запуск сейчас заблокирован. Проверьте условия задачи."
            handoff = preview.get("resource_handoff")
            if isinstance(handoff, dict) and handoff.get("markdown_link"):
                msg = f"{msg}\nОткройте настройку ресурсов: {handoff['markdown_link']}"
            raise LaunchPreparationError(
                first["code"] if first else "launch_blocked",
                msg,
                handoff=handoff,
            )

        try:
            t09_preview = await activation_service.preview(task_id, operation, session=session)
        except (PermissionError, PlannerUnavailable) as exc:
            raise LaunchPreparationError("run_denied", "Нет права управлять запуском этой задачи.") from exc
        except (PlannerConflict, ValueError) as exc:
            raise LaunchPreparationError(
                "activation_changed",
                "Условия запуска изменились. Проверьте предпросмотр заново.",
            ) from exc

    review = {
        "code": uuid4().hex[:12],
        "confirmation": t09_preview["confirmation"],
        "task_title": preview["task_title"],
        "task_version": rev["task_version"],
        "plan_revision": rev["plan_revision"],
        "plan_digest": rev["plan_digest"],
        "scheduled": bool(t09_preview["scheduled"]),
        "reason": t09_preview["reason"],
        "operations": list(preview["effects"]["operations"]),
        "read_only": bool(preview["effects"]["read_only"]),
        "effect_summary": preview["effects"]["summary"],
        "inputs": preview["inputs"]["bindings"],
        "inputs_redacted": bool(preview["inputs"].get("bindings_redacted")),
        "prerequisites": preview["inputs"]["prerequisites"],
        "cost_summary": preview["cost"]["summary"],
        "payer_required": bool(preview["cost"]["payer_required"]),
        "waiting_on": preview["waiting_on"],
    }
    return {
        "task_id": task_id,
        "operation": operation,
        "expected_version": expected_version,
        "expected_revision": expected_revision,
        "review": review,
    }


def launch_confirm_button_prefix(operation: str) -> str:
    return f"да, подтверждаю: {_LAUNCH_BUTTON_ACTIONS[operation]} №"


def is_launch_confirm_verdict_text(text: str) -> bool:
    folded = (text or "").strip().casefold()
    return any(folded.startswith(launch_confirm_button_prefix(op)) for op in LAUNCH_OPERATIONS)


def launch_confirm_verdict(operation: str, code: str) -> str:
    return f"{launch_confirm_button_prefix(operation)}{code}".casefold()


def public_launch_args(args: Any) -> dict[str, Any]:
    """Strip internal signed T09 review tokens from transcript/tool-call logs."""
    if not isinstance(args, dict):
        return {}
    return {k: args[k] for k in ("task_id", "operation", "expected_version", "expected_revision") if k in args}


def launch_review(
    *,
    task_id: int,
    operation: str,
    expected_version: int,
    expected_revision: int,
    review: dict[str, Any],
) -> str:
    """Render the server-verified launch review shown to the user before consent."""
    heading = _LAUNCH_HEADINGS.get(operation, "Подтверждение запуска")
    title = _literal(str(review.get("task_title") or f"Задача №{task_id}"))
    digest = review.get("plan_digest") or "—"
    lines = [
        f"{heading} для задачи №{task_id} — {title}.",
        f"- Ревизии: версия задачи v{expected_version}, версия плана r{expected_revision} (`{digest}`).",
    ]
    bindings = review.get("inputs") or []
    if bindings:
        rendered_bindings = []
        for item in bindings:
            name = item.get("name") or item.get("capability") or "источник"
            cap = item.get("capability") or ""
            path = f" ({item['path']})" if item.get("path") else ""
            rendered_bindings.append(f"{_literal(str(name))}: `{cap}`{path}")
        lines.append("- Входы (ресурсы): " + "; ".join(rendered_bindings) + ".")
    elif review.get("inputs_redacted"):
        lines.append("- Входы (ресурсы): привязки владельца задачи скрыты.")
    else:
        lines.append("- Входы (ресурсы): без внешних привязок.")
    prereqs = review.get("prerequisites") or []
    if prereqs:
        rendered_prereqs = [
            f"№{item['predecessor_id']} ({item.get('requires', 'success')}: {item.get('state', 'pending')})"
            for item in prereqs
        ]
        lines.append("- Зависимости: " + ", ".join(rendered_prereqs) + ".")
    ops = ", ".join(f"`{op}`" for op in (review.get("operations") or [])) or "нет"
    lines.append(f"- Эффекты: операции {ops}. {review.get('effect_summary') or ''}".rstrip())
    lines.append(f"- Стоимость: {review.get('cost_summary') or 'без платной модели.'}")
    waiting_on = review.get("waiting_on") or []
    reason_code = review.get("reason")
    if waiting_on:
        lines.append("- Условия ожидания: " + "; ".join(item["message"] for item in waiting_on) + ".")
    elif isinstance(reason_code, str) and reason_code not in {"ready", ""}:
        lines.append(f"- Состояние условий: {_reason_text(reason_code)}.")
    if isinstance(reason_code, str) and reason_code not in {"ready", "", *WAITING, *SKIPS}:
        lines.append(f"- Блокеры: {_reason_text(reason_code)}.")
    else:
        lines.append("- Блокеры: отсутствуют.")
    action_phrase = _LAUNCH_BUTTON_ACTIONS[operation]
    lines.append(f"Требуется подтверждение: {action_phrase} №{review['code']}.")
    return "\n".join(lines)


def launch_done_line(result: Any) -> str:
    if isinstance(result, dict) and not result.get("error"):
        op = result.get("operation")
        base = _LAUNCH_DONE_LINES.get(op, "Действие по запуску выполнено")
        task_id = result.get("task_id")
        reason = result.get("reason")
        suffix = f" ({_reason_text(reason)})" if isinstance(reason, str) and reason else ""
        return f"Готово · {base} для задачи №{task_id}{suffix}."
    return "Не удалось подтвердить действие запуска. Проверьте задачу и подготовьте предпросмотр заново."


async def task_launch_confirm(
    task_id: int,
    operation: str,
    expected_version: int,
    expected_revision: int,
    review: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute one server-verified T09 activation transition after user confirmation."""
    if operation not in LAUNCH_OPERATIONS:
        raise ValueError("unsupported_operation")
    if not isinstance(review, dict) or not isinstance(review.get("confirmation"), str) or not review["confirmation"]:
        raise ValueError("missing_launch_review")
    if review.get("task_version") != expected_version or review.get("plan_revision") != expected_revision:
        raise PlannerConflict("activation_changed")
    # Keep the planner workspace write lock from the first live check through
    # T09's transition so predecessor edits cannot interleave with confirmation.
    async with async_session_maker() as session, session.begin():
        task = await authorize_task_run(session, task_id, lock=True, member_channel="web")
        stored = await execution_plan_service._revision(session, task)
        if stored is None or task.version != expected_version or stored.revision != expected_revision:
            raise PlannerConflict("activation_changed")
        definition = json.loads(decrypt_pii(stored.definition_encrypted))
        raw_plan = definition.get("plan") if isinstance(definition, dict) else None
        if not isinstance(raw_plan, dict) or _plan_digest(raw_plan) != review.get("plan_digest"):
            raise PlannerConflict("activation_changed")
        if operation in {"activate", "retry"}:
            decision = await assess(session, task)
            if decision.reason not in {"ready", *WAITING, *SKIPS}:
                raise PlannerConflict(decision.reason)

        reason = await activation_service.confirm(task_id, operation, review["confirmation"], session=session)
    return {
        "task_id": task_id,
        "operation": operation,
        "revision": expected_revision,
        "status": "confirmed",
        "reason": reason,
    }
