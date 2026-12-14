"""Authorized procurement Cases handoff: evidence -> task/context -> result link (P22-T94).

Reuses existing canonical services only (KnowledgeSnippet, KnowledgeDocument, canonical Task, TaskRun).
No shadow object stores, no separate permission grants, and no AgentTask dependencies.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlencode

from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.permissions import get_current_user, has_permission
from app.core.tenant_context import current_tenant_id
from app.models.managers.knowledge_manager import BOUNDARIES, permitted_scopes
from app.types import ActionType

CASE_ORIGIN_HREF_RE = re.compile(r"(?:/web)?/cases(?:\?[^#\s]*)?#case-(\d+)\b")

TASK_STATUS_LABELS: dict[str, str] = {
    "todo": "Ожидает",
    "in_progress": "В работе",
    "done": "Выполнена",
    "cancelled": "Отменена",
}

RUN_STATUS_LABELS: dict[str, str] = {
    "pending": "В очереди",
    "running": "Выполняется",
    "done": "Готов результат",
    "failed": "Ошибка запуска",
    "cancelled": "Отменён",
    "unknown": "Статус неизвестен",
    "skipped": "Пропущен",
}

CASES_CAPABILITY_STATES: tuple[dict[str, str], ...] = (
    {
        "key": "evidence_catalog",
        "status": "ready",
        "label": "Авторизованный каталог записей по закупкам",
        "detail": "Показывает сохранённые записи с учётом рабочего пространства, прав доступа и границы данных.",
    },
    {
        "key": "chat_context_handoff",
        "status": "ready",
        "label": "Передача контекста закупки в чат",
        "detail": (
            "Доступна для облачных записей владельцу активного пространства; "
            "для локальных и корпоративных записей отправка в облачный чат явно заблокирована."
        ),
    },
    {
        "key": "canonical_task_handoff",
        "status": "ready",
        "label": "Создание канонической задачи и переходы к результатам",
        "detail": (
            "Передаёт проверенную ссылку на запись в новую задачу, допускает опциональную "
            "настройку сценария и показывает авторизованные связанные задачи, результаты запусков и документы."
        ),
    },
    {
        "key": "comparison_and_approval_workflow",
        "status": "unavailable",
        "label": "Автоматический расчёт КП и сохраняемое версионное согласование",
        "detail": (
            "Недоступно в этом инкременте: доменный расчёт (app/services/cases/approvals.py) "
            "ещё не подключён к постоянному хранилищу и командам согласования (follow-up P22-T94-F2)."
        ),
    },
)


def _positive_int(value: Any) -> bool:
    return type(value) is int and value > 0


def case_anchor_href(case_id: int, boundary: str = "cloud") -> str:
    """Authoritative canonical link to a case evidence card on `/web/cases`."""
    if not _positive_int(case_id) or boundary not in BOUNDARIES:
        raise ValueError("invalid_case_reference")
    return f"/web/cases?{urlencode({'boundary': boundary})}#case-{case_id}"


def case_task_create_href(case_id: int, boundary: str = "cloud", *, scenario_id: int | None = None) -> str:
    """Canonical task creation URL carrying a verified case origin reference."""
    if not _positive_int(case_id) or boundary not in BOUNDARIES:
        raise ValueError("invalid_case_reference")
    params: dict[str, str] = {
        "origin": "case",
        "origin_id": str(case_id),
        "boundary": boundary,
    }
    if scenario_id is not None:
        if not _positive_int(scenario_id):
            raise ValueError("invalid_scenario_id")
        params["scenario_id"] = str(scenario_id)
    return f"/web/tasks/new?{urlencode(params)}"


def case_ids_from_text(text: str | None) -> tuple[int, ...]:
    """Extract distinct positive case evidence IDs referenced in canonical task descriptions."""
    if not text:
        return ()
    seen: list[int] = []
    for match in CASE_ORIGIN_HREF_RE.finditer(text):
        cid = int(match.group(1))
        if cid > 0 and cid not in seen:
            seen.append(cid)
    return tuple(seen)


async def resolve_case_origin(case_id: int, *, boundary: str = "cloud", session=None) -> dict[str, Any]:
    """Server-side fail-closed authorization for `origin='case'` task handoff.

    Checks fresh workspace membership + `scheduling.action.view` (`botaction`) +
    `collection.source.view` (`source`), tenant scope, ACL scope, and boundary.
    Never trusts client-supplied title, ref, or boundary.
    """
    from app.models import KnowledgeSnippet
    from app.services.planner.tasks import PlannerUnavailable
    from app.services.workspace.task_surface import actor_identity

    if not _positive_int(case_id) or boundary not in BOUNDARIES:
        raise ValueError("invalid_origin")

    if session is None:
        async with async_session_maker() as owned, owned.begin():
            return await resolve_case_origin(case_id, boundary=boundary, session=owned)

    user = get_current_user()
    if not (has_permission(user, "botaction", ActionType.VIEW) and has_permission(user, "source", ActionType.VIEW)):
        raise PermissionError("case_origin_denied")

    identity = await actor_identity(session, "botaction")
    await actor_identity(session, "source")

    scopes = permitted_scopes()
    if not scopes:
        raise PermissionError("case_origin_denied")

    snippet = await session.scalar(
        select(KnowledgeSnippet).where(
            KnowledgeSnippet.tenant_id == identity[0],
            KnowledgeSnippet.id == case_id,
            KnowledgeSnippet.context_type == "case",
            KnowledgeSnippet.acl_scope.in_((*scopes, "public")),
            KnowledgeSnippet.data_boundary.in_(BOUNDARIES[boundary]),
        )
    )
    if snippet is None:
        raise PlannerUnavailable("origin_unavailable")

    return {
        "kind": "case",
        "id": snippet.id,
        "title": snippet.title,
        "source_ref": snippet.source_ref,
        "boundary": snippet.data_boundary,
        "href": case_anchor_href(snippet.id, snippet.data_boundary),
    }


def _perms_allows(perms: Any, model_name: str, catalog_key: str, action: str) -> bool:
    if perms is None:
        return False
    return bool(perms.can(model_name, action) or perms.can(catalog_key, action))


async def linked_outputs_for_cases(
    case_ids: Sequence[int],
    *,
    boundary: str = "cloud",
    perms: Any = None,
    session=None,
) -> dict[str, Any]:
    """Read authorized canonical Tasks (+ latest TaskRun result link) and linked Documents for cases.

    Fail-closed: callers without `plannertask.view` receive `tasks_access_state='denied'`
    and zero leaked task titles or counts. No shadow object store and no `AgentTask` reads.
    """
    valid_ids = tuple(dict.fromkeys(cid for cid in case_ids if _positive_int(cid)))
    tasks_by_case: dict[int, list[dict[str, Any]]] = {cid: [] for cid in valid_ids}
    documents_by_case: dict[int, list[dict[str, Any]]] = {cid: [] for cid in valid_ids}

    can_view_tasks = _perms_allows(perms, "plannertask", "planner.task", "view")
    can_view_sources = _perms_allows(perms, "source", "collection.source", "view")
    tasks_access_state = "available" if can_view_tasks else "denied"
    documents_access_state = "available" if can_view_sources else "denied"

    if not valid_ids or boundary not in BOUNDARIES or current_tenant_id() is None:
        return {
            "tasks_by_case": tasks_by_case,
            "documents_by_case": documents_by_case,
            "tasks_access_state": tasks_access_state,
            "documents_access_state": documents_access_state,
        }

    if session is None:
        async with async_session_maker() as owned, owned.begin():
            return await linked_outputs_for_cases(
                valid_ids,
                boundary=boundary,
                perms=perms,
                session=owned,
            )

    if can_view_tasks:
        from app.models.planner import Task, TaskRun
        from app.services.planner.canonical_tasks import task_service

        try:
            identity = await task_service.action_actor(session, ActionType.VIEW)
        except PermissionError:
            tasks_access_state = "denied"
        else:
            tenant_id, actor_id, role = identity
            rows = list(
                (
                    await session.scalars(
                        select(Task)
                        .where(
                            Task.tenant_id == tenant_id,
                            Task.deleted_at.is_(None),
                            Task.recurrence_source == "planner",
                            task_service.visibility(actor_id, role),
                        )
                        .order_by(Task.id.desc())
                        .limit(200)
                    )
                ).all()
            )
            valid_set = set(valid_ids)
            matched: list[tuple[Any, tuple[int, ...]]] = []
            for row in rows:
                projected = task_service.project(row)
                referenced = tuple(cid for cid in case_ids_from_text(projected.description) if cid in valid_set)
                if referenced:
                    matched.append((projected, referenced))

            latest_runs: dict[int, Any] = {}
            if matched:
                matched_task_ids = tuple(proj.id for proj, _ in matched)
                run_rows = list(
                    (
                        await session.scalars(
                            select(TaskRun)
                            .where(
                                TaskRun.tenant_id == tenant_id,
                                TaskRun.task_id.in_(matched_task_ids),
                            )
                            .order_by(TaskRun.task_id, TaskRun.id.desc())
                        )
                    ).all()
                )
                for run in run_rows:
                    latest_runs.setdefault(run.task_id, run)

            for projected, referenced in matched:
                latest_run = latest_runs.get(projected.id)
                entry = {
                    "id": projected.id,
                    "title": projected.title,
                    "status": projected.status,
                    "status_label": TASK_STATUS_LABELS.get(projected.status, projected.status),
                    "task_url": f"/web/tasks/{projected.id}",
                    "results_url": f"/web/tasks/{projected.id}/results" if latest_run is not None else None,
                    "latest_run_id": latest_run.id if latest_run is not None else None,
                    "latest_run_status": latest_run.status if latest_run is not None else None,
                    "latest_run_label": (
                        RUN_STATUS_LABELS.get(latest_run.status, latest_run.status) if latest_run is not None else None
                    ),
                }
                for cid in referenced:
                    tasks_by_case[cid].append(entry)

    if can_view_sources:
        from app.models import KnowledgeDocument

        scopes = permitted_scopes()
        if not scopes:
            documents_access_state = "denied"
        else:
            docs = list(
                (
                    await session.scalars(
                        select(KnowledgeDocument)
                        .where(
                            KnowledgeDocument.tenant_id == current_tenant_id(),
                            KnowledgeDocument.case_evidence_id.in_(valid_ids),
                            KnowledgeDocument.acl_scope.in_((*scopes, "public")),
                            KnowledgeDocument.data_boundary.in_(BOUNDARIES[boundary]),
                        )
                        .order_by(KnowledgeDocument.id.desc())
                    )
                ).all()
            )
            for doc in docs:
                cid = getattr(doc, "case_evidence_id", None)
                if cid in documents_by_case:
                    doc_boundary = getattr(doc, "data_boundary", boundary) or boundary
                    documents_by_case[cid].append(
                        {
                            "id": doc.id,
                            "title": doc.title,
                            "document_type": getattr(doc, "document_type", ""),
                            "data_boundary": doc_boundary,
                            "url": f"/web/documents/manage/{doc.id}?{urlencode({'boundary': doc_boundary})}",
                        }
                    )

    return {
        "tasks_by_case": tasks_by_case,
        "documents_by_case": documents_by_case,
        "tasks_access_state": tasks_access_state,
        "documents_access_state": documents_access_state,
    }


async def scenario_choices_for_cases(*, perms: Any = None, session=None) -> list[dict[str, Any]]:
    """Active workspace scenarios offered for optional scenario customization on `/web/cases`."""
    if not _perms_allows(perms, "agentscenario", "analysis.scenario", "view"):
        return []
    tenant_id = current_tenant_id()
    if tenant_id is None:
        return []
    if session is None:
        async with async_session_maker() as owned, owned.begin():
            return await scenario_choices_for_cases(perms=perms, session=owned)

    from app.models import AgentScenario

    rows = list(
        (
            await session.scalars(
                select(AgentScenario)
                .where(AgentScenario.tenant_id == tenant_id, AgentScenario.is_active.is_(True))
                .order_by(AgentScenario.name.asc(), AgentScenario.id.asc())
                .limit(50)
            )
        ).all()
    )
    return [{"id": row.id, "name": row.name} for row in rows]
