"""Read-time unified Tasks hub: one list and one card over the canonical task.

The hub never copies task or run state and never starts work. Every mutation goes
through the owning service (planner aggregate, execution plan, run admission,
decision, deletion); this module only projects what those services authorize for
the current actor.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, select
from sqlalchemy.dialects.postgresql import distinct_on

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import get_current_user, has_permission
from app.models.identity.user import User
from app.models.planner import Task, TaskParticipant, TaskRun, TaskTrigger
from app.models.tenancy.tenant_user import TenantUser
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.contracts import TaskOut
from app.services.task_run_outcomes import run_outcome
from app.tasks.cron import cron_to_human
from app.types import ActionType

PAGE_SIZE = 50
SCOPES = ("mine", "team")
OPEN_STATUSES = ("todo", "in_progress")
STATUS_LABELS = {"todo": "Ожидает", "in_progress": "В работе", "done": "Завершено", "cancelled": "Отменено"}
PRIORITY_LABELS = {"low": "Низкий", "medium": "Обычный", "high": "Высокий", "critical": "Критический"}
VISIBILITY_LABELS = {"private": "Личная", "shared": "Для команды", "workspace": "Всем в пространстве"}
RUN_STATUS_LABELS = {
    "pending": "в очереди",
    "running": "выполняется",
    "done": "результат готов",
    "failed": "ошибка",
    "cancelled": "отменено",
    "unknown": "статус уточняется",
}


def can_manage_tasks() -> bool:
    return has_permission(get_current_user(), "plannertask", ActionType.UPDATE)


def _deadline_fields(row: TaskOut) -> dict:
    """Round-trip a timed deadline in the same zone as the edit form."""
    from zoneinfo import ZoneInfo

    local = row.due_at.astimezone(ZoneInfo(row.timezone)) if row.due_at else None
    return {
        "due_input": local.date().isoformat() if local else str(row.due_date or ""),
        "due_time_input": local.strftime("%H:%M") if local else "",
    }


def _labels(row: TaskOut) -> dict:
    return {
        "status_label": STATUS_LABELS.get(row.status, row.status),
        "priority_label": PRIORITY_LABELS.get(row.priority, row.priority),
        "visibility_label": VISIBILITY_LABELS.get(row.visibility, row.visibility),
    }


async def _latest_runs(session, task_ids) -> dict[int, dict]:
    """Newest receipt per listed task, bounded by the page size."""
    if not task_ids:
        return {}
    rows = await session.scalars(
        select(TaskRun)
        .where(TaskRun.task_id.in_(tuple(task_ids)))
        .ext(distinct_on(TaskRun.task_id))
        .order_by(TaskRun.task_id, TaskRun.id.desc())
    )
    latest: dict[int, dict] = {}
    for run in rows:
        outcome = run_outcome(run)
        latest[run.task_id] = {
            "run_id": run.id,
            "status": run.status,
            "status_label": RUN_STATUS_LABELS.get(run.status, run.status),
            # Bounded, privacy-safe explanation for the row hint; the same
            # wording the live modal and notification use.
            "outcome_title": outcome.get("title", ""),
            "outcome_hint": outcome.get("hint") or outcome.get("message") or "",
        }
    return latest


async def _active_runs(session, task_ids) -> dict[int, dict]:
    """Newest current run and its observed record counts, bounded by the page."""
    if not task_ids:
        return {}
    from app.models import Job
    from app.services.workspace.task_card_progress import counted_phase_progress
    from app.web.task_progress import canonical_run_progress

    rows = await session.execute(
        select(TaskRun, Job)
        .outerjoin(
            Job,
            and_(Job.id == TaskRun.job_id, Job.tenant_id == TaskRun.tenant_id, Job.task_run_id == TaskRun.id),
        )
        .where(TaskRun.task_id.in_(tuple(task_ids)), TaskRun.status.in_(("pending", "running")))
        .ext(distinct_on(TaskRun.task_id))
        .order_by(TaskRun.task_id, TaskRun.id.desc())
    )
    active: dict[int, dict] = {}
    for run, job in rows:
        active.setdefault(
            run.task_id,
            {
                "id": run.id,
                "status": run.status,
                "status_label": RUN_STATUS_LABELS.get(run.status, run.status),
                "progress": counted_phase_progress(canonical_run_progress(run, job)),
            },
        )
    return active


async def _task_triggers(session, task_ids) -> dict[int, dict]:
    if not task_ids:
        return {}
    rows = await session.scalars(select(TaskTrigger).where(TaskTrigger.task_id.in_(tuple(task_ids))))
    result: dict[int, dict] = {}
    for row in rows:
        cron_expr = (row.cron_expression or "").strip()
        label = cron_to_human(cron_expr) if cron_expr and cron_expr != "@once" else ""
        result[row.task_id] = {
            "next_run_at": row.next_due_at if row.enabled else None,
            "schedule_cron": cron_expr,
            "schedule_enabled": bool(row.enabled),
            "schedule_label": label,
            "schedule_timezone": row.timezone_name or "",
        }
    return result


async def _next_runs(session, task_ids) -> dict[int, object]:
    triggers = await _task_triggers(session, task_ids)
    return {task_id: info["next_run_at"] for task_id, info in triggers.items() if info["next_run_at"] is not None}


async def _delegable(session, task_ids) -> set[int]:
    """Tasks whose execution may be handed to the agent: open, with a scenario."""
    from app.services.task_chat import task_chat_service

    eligible = set()
    for task_id in task_ids:
        action = await task_chat_service.open_task_chat(task_id, session=session)
        if action.reason == "ai_chat_denied":
            return set()
        if action.available and action.delegation:
            eligible.add(task_id)
    return eligible


async def _task_scenarios(session, identity, task_ids) -> dict[int, dict]:
    """Inspect latest task plan revisions to expose attached scenarios and manual launch revisions."""
    if not task_ids:
        return {}
    from app.core.pii import PIIError
    from app.models import AgentScenario, TaskPlanRevision
    from app.services.execution_plan_contracts import ExecutionPlanError
    from app.services.task_chat import _latest_definition, _may_view_scenario

    rows = list(
        await session.scalars(
            select(TaskPlanRevision)
            .where(
                TaskPlanRevision.tenant_id == identity[0],
                TaskPlanRevision.task_id.in_(tuple(task_ids)),
            )
            .order_by(TaskPlanRevision.task_id, TaskPlanRevision.revision.desc())
        )
    )

    latest_by_task: dict[int, TaskPlanRevision] = {}
    for row in rows:
        t_id = getattr(row, "task_id", None)
        if isinstance(t_id, int) and t_id not in latest_by_task:
            latest_by_task[t_id] = row

    if not latest_by_task:
        return {}

    may_view = _may_view_scenario(identity[2]) and has_permission(get_current_user(), "agentscenario", ActionType.VIEW)
    scenario_ids: set[int] = set()
    parsed_by_task: dict[int, tuple[bool, bool, int | None, str, int | None]] = {}
    for t_id, stored in latest_by_task.items():
        rev = int(stored.revision) if getattr(stored, "revision", None) else None
        try:
            plan, methodology = _latest_definition(stored)
            scenario_steps = [step for step in plan.steps if step.scenario_id is not None]
        except (ExecutionPlanError, PIIError, ValueError, KeyError, TypeError):
            # Fail closed on undecodable plans: treat scenario as attached without leaking names.
            parsed_by_task[t_id] = (True, False, None, "", None)
            continue

        is_collect_only = bool(
            plan.steps and not scenario_steps and any(step.operation == "social.collect" for step in plan.steps)
        )
        has_scenario = bool(scenario_steps)
        run_rev = rev if plan.steps else None
        ref_id: int | None = None
        fallback_name = "Только собрать публикации" if is_collect_only else ""
        if scenario_steps and may_view:
            last_step = scenario_steps[-1]
            ref_id = int(last_step.scenario_id)
            scenario_ids.add(ref_id)
            snapshot = (methodology.get("scenarios") or {}).get(str(ref_id)) or {}
            fallback_name = str(snapshot.get("name") or last_step.name or "")
        parsed_by_task[t_id] = (has_scenario, is_collect_only, ref_id, fallback_name, run_rev)

    scenario_names: dict[int, str] = {}
    if scenario_ids:
        sc_rows = await session.scalars(
            select(AgentScenario).where(
                AgentScenario.tenant_id == identity[0],
                AgentScenario.id.in_(tuple(scenario_ids)),
            )
        )
        for sc in sc_rows:
            if getattr(sc, "id", None) and getattr(sc, "name", None):
                scenario_names[int(sc.id)] = str(sc.name)

    return {
        t_id: {
            "has_scenario": has_scenario,
            "scenario_name": (
                (scenario_names.get(ref_id) or fallback_name)
                if ((has_scenario or is_collect_only) and (ref_id is None or may_view))
                else ""
            ),
            "run_revision": run_rev,
        }
        for t_id, (has_scenario, is_collect_only, ref_id, fallback_name, run_rev) in parsed_by_task.items()
    }


def _validate_task_query(*, scope="mine", status="open", priority=None, before_id=None):
    if (
        scope not in SCOPES
        or status not in {"all", "open", *STATUS_LABELS}
        or (priority is not None and priority not in PRIORITY_LABELS)
    ):
        raise ValueError("invalid_task_query")
    if before_id is not None and (type(before_id) is not int or before_id <= 0):
        raise ValueError("invalid_task_query")


def _apply_task_filters(query, identity, *, scope="mine", status="open", priority=None):
    query = query.where(Task.tenant_id == identity[0], task_service.visibility(identity[1], identity[2]))
    query = task_service.filter_list(query, identity, "team" if scope == "team" else "mine")
    if status == "open":
        from app.services.workspace.task_queries import default_task_visibility

        query = query.where(default_task_visibility())
    elif status != "all":
        query = query.where(Task.status == status)
    if priority is not None:
        query = query.where(Task.priority == priority)
    return query


async def _hydrate_task_items(session, identity, rows) -> list[dict]:
    items = await task_service.project_for_actor(rows, session, identity) if rows else []
    ids = [item.id for item in items]
    latest = await _latest_runs(session, ids)
    active = await _active_runs(session, ids)
    triggers = await _task_triggers(session, ids)
    scenarios = await _task_scenarios(session, identity, ids)
    delegable = await _delegable(
        session,
        [
            item.id
            for item in items
            if item.status in OPEN_STATUSES and scenarios.get(item.id, {}).get("has_scenario", False)
        ],
    )
    editable = {row.id for row in rows if await task_service._can_edit(session, row, identity)}
    runnable = {row.id for row in rows if await task_service.can_run(session, row, identity)}
    from app.services.task_editor_drafts import setup_draft_affordances

    # _task_scenarios keys include collect-only and unreadable saved revisions.
    drafts, chat_available = await setup_draft_affordances(
        session, identity, rows, planned_ids=scenarios, editable_ids=editable
    )
    commitment_ids: set[int] = set()
    if ids:
        from app.services.workspace.task_queries import approved_commitment

        commitment_ids = set(
            await session.scalars(
                select(Task.id).where(Task.tenant_id == identity[0], Task.id.in_(ids), approved_commitment())
            )
        )
    return [
        {
            **item.model_dump(),
            **_labels(item),
            "href": f"/web/tasks/{item.id}",
            "latest_run": latest.get(item.id),
            "active_run": active.get(item.id),
            "next_run_at": triggers.get(item.id, {}).get("next_run_at"),
            "schedule_cron": triggers.get(item.id, {}).get("schedule_cron", ""),
            "schedule_enabled": triggers.get(item.id, {}).get("schedule_enabled", False),
            "schedule_label": triggers.get(item.id, {}).get("schedule_label", ""),
            "delegable": item.id in delegable and item.id in runnable,
            "setup_draft": item.id in drafts,
            "can_resume_setup": item.id in drafts and chat_available,
            "editable": item.id in editable,
            "can_run": item.id in runnable,
            "is_commitment": item.id in commitment_ids,
            "has_scenario": scenarios.get(item.id, {}).get("has_scenario", False),
            "scenario_name": scenarios.get(item.id, {}).get("scenario_name", ""),
            "run_revision": scenarios.get(item.id, {}).get("run_revision"),
        }
        for item in items
    ]


async def task_list(
    *,
    scope="mine",
    before_id=None,
    status="open",
    priority=None,
    filters=(),
    timezone_name=None,
    now=None,
):
    """Actor-scoped page of canonical tasks plus their due/run annotations and intersecting filters."""
    from app.services.workspace.task_queries import (
        FILTER_LABELS,
        day_bounds,
        deadline_pressure,
        parse_filters,
        predicates,
    )

    _validate_task_query(scope=scope, status=status, priority=priority, before_id=before_id)
    parsed_filters = parse_filters(filters) if filters else ()
    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.VIEW)
        query = _apply_task_filters(select(Task), identity, scope=scope, status=status, priority=priority)
        if parsed_filters:
            tz = timezone_name
            if tz is None:
                from app.models import Tenant

                tz = (await session.scalar(select(Tenant.timezone).where(Tenant.id == identity[0]))) or "UTC"
            today, start_utc, end_utc = day_bounds(tz, now=now)
            now_utc = (now or datetime.now(start_utc.tzinfo)).astimezone(start_utc.tzinfo)
            conditions = predicates(parsed_filters, today=today, start_utc=start_utc, end_utc=end_utc, now=now_utc)
            if conditions:
                query = query.where(*conditions)
        if before_id is not None:
            query = query.where(Task.id < before_id)
        rows = list(
            (
                await session.scalars(
                    query.order_by(Task.id.desc()).limit(PAGE_SIZE + 1).execution_options(populate_existing=True)
                )
            ).all()
        )
        page_rows = rows[:PAGE_SIZE]
        items = await _hydrate_task_items(session, identity, page_rows)
        # Overdue is an open task whose deadline has passed; the row border uses
        # it. Each task carries its own timezone, so no extra tenant lookup is
        # needed and the deadline is compared on the task's own calendar.
        by_id = {row.id: row for row in page_rows}
        for item in items:
            row = by_id.get(item["id"])
            if row is None:
                item["overdue"] = False
                continue
            row_tz = getattr(row, "timezone", None)
            if not isinstance(row_tz, str) or not row_tz.strip():
                row_tz = "UTC"
            row_today, row_start, _row_end = day_bounds(row_tz, now=now)
            row_now = (now or datetime.now(row_start.tzinfo)).astimezone(row_start.tzinfo)
            item["overdue"] = bool(
                getattr(row, "status", None) in OPEN_STATUSES
                and (
                    (getattr(row, "due_date", None) is not None and row.due_date < row_today)
                    or (getattr(row, "due_at", None) is not None and row.due_at < row_now)
                )
            )
        if "important" in parsed_filters:
            for item in items:
                item["deadline_pressure"] = deadline_pressure(by_id[item["id"]], today, start_utc.tzinfo)
        return {
            "items": items,
            "scope": scope,
            "status_filter": status,
            "priority_filter": priority or "",
            "filters": list(parsed_filters),
            "filter_labels": [FILTER_LABELS[name] for name in parsed_filters],
            "next_before_id": rows[PAGE_SIZE - 1].id if len(rows) > PAGE_SIZE else None,
            "can_team": True,
            "can_manage": can_manage_tasks(),
        }


async def task_cards_by_ids(
    task_ids,
    *,
    scope="mine",
    status="open",
    priority=None,
    filters=(),
    timezone_name=None,
    now=None,
) -> dict[int, dict]:
    """Hydrate canonical task cards for calendar/detail views with the same actor filters as task_list."""
    from app.services.workspace.task_queries import day_bounds, parse_filters, predicates

    _validate_task_query(scope=scope, status=status, priority=priority)
    parsed_filters = parse_filters(filters) if filters else ()
    clean_ids = sorted({int(tid) for tid in task_ids if isinstance(tid, int) and tid > 0})
    if not clean_ids:
        return {}
    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.VIEW)
        query = _apply_task_filters(select(Task), identity, scope=scope, status=status, priority=priority).where(
            Task.id.in_(tuple(clean_ids))
        )
        if parsed_filters:
            tz = timezone_name
            if tz is None:
                from app.models import Tenant

                tz = (await session.scalar(select(Tenant.timezone).where(Tenant.id == identity[0]))) or "UTC"
            today, start_utc, end_utc = day_bounds(tz, now=now)
            now_utc = (now or datetime.now(start_utc.tzinfo)).astimezone(start_utc.tzinfo)
            conditions = predicates(parsed_filters, today=today, start_utc=start_utc, end_utc=end_utc, now=now_utc)
            if conditions:
                query = query.where(*conditions)
        rows = list((await session.scalars(query.execution_options(populate_existing=True))).all())
        cards = await _hydrate_task_items(session, identity, rows)
        return {card["id"]: card for card in cards}


async def pending_decisions(*, perms=None, limit=5):
    """«Ждут моего решения»: the same authorized projection the inbox uses."""
    from app.services.commands import approval_inbox

    try:
        page = await approval_inbox.list_items(limit=limit, status_filter="pending", perms=perms)
    except (PermissionError, LookupError, ValueError):
        # The badge may still show a count from another projection; an
        # unavailable list says so instead of looking like "nothing waits".
        return {"items": [], "total": None}
    return {"items": page.get("items", [])[:limit], "total": len(page.get("items", []))}


async def members(limit=100):
    """Active workspace members with rights above read-only viewer."""
    from app.core.tenant_context import current_tenant_id
    from app.models.tenancy.workspace_role import WorkspaceRole
    from app.services.tenancy.member_roles import BY_KEY, COLLABORATOR_ROLE_GRANTS

    tenant_id = current_tenant_id()
    if type(tenant_id) is not int or tenant_id <= 0:
        return []
    eligible_roles = tuple(COLLABORATOR_ROLE_GRANTS)
    async with async_session_maker() as session, session.begin():
        rows = await session.execute(
            select(User.id, User.username, WorkspaceRole.codename)
            .join(TenantUser, TenantUser.user_id == User.id)
            .join(WorkspaceRole, WorkspaceRole.id == TenantUser.role_id)
            .where(
                TenantUser.tenant_id == tenant_id,
                TenantUser.is_active.is_(True),
                User.is_active.is_(True),
                WorkspaceRole.codename.in_(eligible_roles),
            )
            .order_by(User.username)
            .limit(limit)
        )
        return [
            {
                "id": user_id,
                "username": username,
                "role": str(codename),
                "role_label": BY_KEY[str(codename)].label if str(codename) in BY_KEY else "",
            }
            for user_id, username, codename in rows
        ]


async def workspace_owner_id() -> int | None:
    """Resolve the primary active owner user ID for the current workspace."""
    from app.core.tenant_context import current_tenant_id
    from app.models.tenancy.workspace_role import WorkspaceRole

    tenant_id = current_tenant_id()
    if type(tenant_id) is not int or tenant_id <= 0:
        return None
    async with async_session_maker() as session, session.begin():
        return await session.scalar(
            select(TenantUser.user_id)
            .join(WorkspaceRole, WorkspaceRole.id == TenantUser.role_id)
            .join(User, User.id == TenantUser.user_id)
            .where(
                TenantUser.tenant_id == tenant_id,
                TenantUser.is_active.is_(True),
                User.is_active.is_(True),
                WorkspaceRole.codename == "owner",
            )
            .order_by(TenantUser.id.asc())
            .limit(1)
        )


async def sync_collaborators(
    task_id: int,
    collaborator_ids: list[int],
    *,
    grants: dict[int, tuple[bool, bool]] | None = None,
    expected_version: int,
    session=None,
) -> int:
    """Sync collaborator TaskParticipants to match desired user IDs; returns final task version.

    Every desired member is validated before the first write, so a rejected
    membership never starts removing the collaborators that were kept.
    """
    from app.models.tenancy.workspace_role import WorkspaceRole
    from app.services.planner.canonical_tasks import UpdateParticipation
    from app.services.tenancy.member_roles import COLLABORATOR_ROLE_GRANTS

    if session is None:
        async with async_session_maker() as owned_session, owned_session.begin():
            return await sync_collaborators(
                task_id, collaborator_ids, grants=grants, expected_version=expected_version, session=owned_session
            )

    identity = await task_service.action_actor(session, ActionType.UPDATE)
    row = await task_service._task(session, task_id, identity, lock=True)
    if identity[1] != row.owner_user_id:
        raise PermissionError("task_share_denied")
    task_service._editable(row, expected_version)
    desired = {uid for uid in collaborator_ids if type(uid) is int and uid > 0 and uid != row.owner_user_id}
    if desired and row.visibility == "private":
        raise ValueError("collaborators_require_shared_visibility")
    member_roles_by_uid: dict[int, str] = {}
    if desired:
        role_rows = await session.execute(
            select(TenantUser.user_id, WorkspaceRole.codename)
            .join(User, User.id == TenantUser.user_id)
            .join(WorkspaceRole, WorkspaceRole.id == TenantUser.role_id)
            .where(
                TenantUser.tenant_id == row.tenant_id,
                TenantUser.user_id.in_(tuple(sorted(desired))),
                TenantUser.is_active.is_(True),
                User.is_active.is_(True),
                WorkspaceRole.codename.in_(tuple(COLLABORATOR_ROLE_GRANTS)),
            )
        )
        member_roles_by_uid = {uid: str(codename) for uid, codename in role_rows}
        if set(member_roles_by_uid) != desired:
            raise ValueError("collaborator_unavailable")
    existing = set(
        await session.scalars(
            select(TaskParticipant.user_id).where(
                TaskParticipant.tenant_id == row.tenant_id,
                TaskParticipant.task_id == row.id,
                TaskParticipant.role == "collaborator",
            )
        )
    )
    if desired and row.visibility == "private":
        raise ValueError("collaborators_require_shared_visibility")
    version = expected_version
    for uid in sorted(existing - desired):
        updated = await task_service.set_participant(
            task_id,
            UpdateParticipation(expected_version=version, user_id=uid, role="collaborator", enabled=False),
            session=session,
        )
        version = updated.version
    for uid in sorted(desired):
        if grants is not None:
            run, edit = grants.get(uid, (False, False))
        else:
            run, edit = COLLABORATOR_ROLE_GRANTS.get(member_roles_by_uid.get(uid, ""), (False, False))
        updated = await task_service.set_participant(
            task_id,
            UpdateParticipation(
                expected_version=version,
                user_id=uid,
                role="collaborator",
                enabled=True,
                can_run=run,
                can_edit_queries=edit,
            ),
            session=session,
        )
        version = updated.version
    return version


async def create_task(
    *,
    title,
    description="",
    due_at=None,
    due_date=None,
    timezone_name="UTC",
    assignee_id=None,
    priority="medium",
    visibility="private",
    origin=None,
    origin_id=None,
    boundary="cloud",
    thread_id=None,
    status="todo",
    session=None,
):
    """Canonical creation. A saved task is work to do, never an immediate run."""
    from app.services.workspace.task_surface import quick_origin

    if session is None:
        async with async_session_maker() as owned_session, owned_session.begin():
            return await create_task(
                title=title,
                status=status,
                description=description,
                due_at=due_at,
                due_date=due_date,
                timezone_name=timezone_name,
                assignee_id=assignee_id,
                priority=priority,
                visibility=visibility,
                origin=origin,
                origin_id=origin_id,
                boundary=boundary,
                thread_id=thread_id,
                session=owned_session,
            )
    await task_service.action_actor(session, ActionType.CREATE)
    if status not in OPEN_STATUSES:
        raise ValueError("invalid_task_status")
    reference = await quick_origin(
        origin=origin, origin_id=origin_id, boundary=boundary, thread_id=thread_id, session=session
    )
    if reference is not None:
        description = f"{description}\n\n{reference['href']}".strip()
    request = CreateTask(
        title=title,
        description=description,
        due_at=due_at,
        due_date=due_date if due_at is None else None,
        timezone=timezone_name,
        assignee_id=assignee_id,
        priority=priority,
        visibility=visibility,
    )
    created = await task_service.create(request, session=session)
    if status != "todo":
        from app.services.planner.canonical_tasks import UpdateTask

        return await task_service.update(
            created.id, UpdateTask(expected_version=created.version, scope="occurrence", status=status), session=session
        )
    return created


async def may_edit_plan(session, row, identity) -> bool:
    """Whether the actor may edit the task's plan and view sources: the detail gate for projections."""
    return (
        row.recurrence_source == "planner"
        and task_service.action_allowed(identity, ActionType.UPDATE)
        and has_permission(get_current_user(), "source", ActionType.VIEW)
        and row.owner_user_id == identity[1]
    )


async def authorized_card_row(session, task_id, *, member_channel=None, edit=False):
    """Resolve current task access for the card and its private subresources."""
    identity = await task_service.action_actor(
        session, ActionType.UPDATE if edit else ActionType.VIEW, member_channel=member_channel
    )
    if edit and not task_service.action_allowed(identity, ActionType.VIEW):
        raise PermissionError("task_view_denied")
    row = await task_service._task(session, task_id, identity, lock=edit)
    if row.recurrence_source == "legacy_agent" and not has_permission(get_current_user(), "agenttask", ActionType.VIEW):
        raise PermissionError("task_view_denied")
    return identity, row


async def card(task_id, *, perms=None, boundary="cloud"):
    """Card projection: the task summary, its receipts and its authorized actions."""
    from app.services.workspace.task_surface import canonical_task_actions

    async with async_session_maker() as session, session.begin():
        identity, row = await authorized_card_row(session, task_id)
        (item,) = await task_service.project_for_actor([row], session, identity, authoritative=True)
        trigger = await session.scalar(
            select(TaskTrigger)
            .where(TaskTrigger.tenant_id == row.tenant_id, TaskTrigger.task_id == row.id)
            .execution_options(populate_existing=True)
        )
        participants = list(
            await session.execute(
                select(
                    User.id,
                    User.username,
                    TaskParticipant.role,
                    TaskParticipant.can_run,
                    TaskParticipant.can_edit_queries,
                )
                .join(TaskParticipant, TaskParticipant.user_id == User.id)
                .where(TaskParticipant.tenant_id == row.tenant_id, TaskParticipant.task_id == row.id)
                .order_by(TaskParticipant.role, User.id)
            )
        )
        query_fields = []
        query_pause = False
        query_editor = row.owner_user_id != identity[1] and await task_service.can_edit_queries(session, row, identity)
        paused_owner = row.owner_user_id == identity[1] and trigger is not None and not trigger.enabled
        if query_editor or paused_owner:
            import json

            from app.core.pii import PIIError, decrypt_pii
            from app.services.task_execution_plans import execution_plan_service
            from app.services.task_query_edit import editable_queries

            stored = await execution_plan_service._revision(session, row)
            if stored is not None:
                try:
                    if query_editor:
                        query_fields = editable_queries(stored)
                    elif stored.revision == trigger.revision:
                        meta = json.loads(decrypt_pii(stored.definition_encrypted)).get("revision_meta") or {}
                        query_pause = meta.get("source") == "query_edit"
                except (PIIError, ValueError, KeyError, TypeError):
                    pass
        scenarios = await _task_scenarios(session, identity, [item.id])
        sc_info = scenarios.get(item.id, {})
        from app.web.task_editor import PLATFORMS, read_editor_plan

        # Plan values, source summaries and the scenario reference follow the same
        # actor rights as the editor: only an editor who may view sources sees
        # the detail; everyone else gets the coarse automation kind.
        can_edit_plan = await may_edit_plan(session, row, identity)
        plan_values, sources = await read_editor_plan(session, row, identity=identity, detail=can_edit_plan)
        paused_by_username = None
        if item.paused_by_user_id:
            paused_by_username = await session.scalar(select(User.username).where(User.id == item.paused_by_user_id))
        owner_username = await session.scalar(select(User.username).where(User.id == row.owner_user_id)) or ""
        task_type = plan_values.get("task_type") or (
            "manual" if not plan_values and not sc_info.get("has_scenario") else ""
        )
        task_type_labels = {
            "manual": "Выполнить вручную",
            "social": "Мониторинг соцсетей",
            "mail": "Мониторинг почты и переписки",
            "web": "Веб-исследование",
            "documents": "Документы и файлы",
            "crm": "Работа с CRM",
            "work": "Задачи и календарь",
        }
        from app.services.task_editor_drafts import read_draft

        try:
            editor_draft = await read_draft(item.id, session=session) if not plan_values else {}
        except (PermissionError, ValueError, LookupError):
            editor_draft = {}
        platforms_list = plan_values.get("platforms") or (
            [plan_values["platform"]] if plan_values.get("platform") else []
        )
        platform_label = ", ".join(PLATFORMS.get(p, p) for p in platforms_list)
        from app.services.communications.commitments import commitment_service
        from app.services.workspace.task_notes import has_visible_notes

        try:
            commitment_info = await commitment_service.resolve_citation(session, row.id, identity=identity)
        except (AttributeError, TypeError, PermissionError, LookupError, ValueError):
            commitment_info = {"is_commitment": False}
        has_notes = await has_visible_notes(session, row, identity[1])
        from app.services.task_run_prerequisites import activation_service
        from app.services.task_search_batches import preview

        search_preview = await preview(session, row, identity)
        summary = {
            **item.model_dump(),
            **_labels(item),
            "commitment": commitment_info,
            "is_commitment": bool(commitment_info.get("is_commitment")),
            "has_notes": has_notes,
            "search_preview": search_preview,
            "activation": await activation_service.for_card(session, row, identity),
            "can_scan_folder": await task_service.can_run(session, row, identity),
            "href": f"/web/tasks/{item.id}",
            "can_share": row.owner_user_id == identity[1],
            "query_fields": query_fields,
            "query_pause": query_pause,
            "has_scenario": sc_info.get("has_scenario", False),
            "scenario_name": sc_info.get("scenario_name", ""),
            "run_revision": sc_info.get("run_revision"),
            "paused_by_username": paused_by_username or "",
            "owner_username": owner_username,
            "plan_values": plan_values,
            "can_edit_plan": can_edit_plan,
            "editor_draft": editor_draft,
            "source_names": [source["name"] for source in sources],
            "sources": sources,
            "task_type_label": task_type_labels.get(task_type, "Расширенный план" if plan_values else ""),
            "platforms": platforms_list,
            "platform_label": platform_label,
            "trigger": (
                {
                    "enabled": trigger.enabled,
                    "cron": trigger.cron_expression,
                    "schedule_label": cron_to_human(trigger.cron_expression),
                    "timezone": trigger.timezone_name,
                    "next_due_at": trigger.next_due_at,
                    "revision": trigger.revision,
                }
                if trigger is not None
                else None
            ),
            "participants": [
                {"user_id": user_id, "username": username, "role": role, "can_run": run, "can_edit_queries": edit}
                for user_id, username, role, run, edit in participants
            ],
            **_deadline_fields(item),
        }
    actions = await canonical_task_actions(task_id, perms=perms, boundary=boundary)
    receipts = await run_history(task_id)
    return {"task": summary, "actions": actions, "receipts": receipts}


async def set_schedule(task_id, *, revision, expected_version, enabled):
    """Arm or disarm the published schedule; never starts work by itself."""
    from app.services.task_run_triggers import task_trigger_service

    return await task_trigger_service.configure(
        task_id, revision=revision, expected_version=expected_version, enabled=enabled
    )


async def reschedule(task_id, *, expected_version, due_at=None, due_date=None, timezone_name="UTC", session=None):
    from app.services.planner.contracts import TaskReschedule

    return await task_service.reschedule(
        task_id,
        TaskReschedule(
            expected_version=expected_version,
            scope="occurrence",
            due_at=due_at,
            due_date=due_date if due_at is None else None,
            timezone=timezone_name,
        ),
        **({"session": session} if session is not None else {}),
    )


def tomorrow_deadline(task, *, now: datetime) -> tuple[datetime | None, date | None]:
    """Tomorrow in the task timezone: the day after ``now`` there, never an incremented deadline.

    A timed deadline keeps its local clock time on the new day; an all-day or
    missing deadline becomes an all-day date. Overdue and far-future deadlines
    are both replaced by the same tomorrow.
    """
    zone = ZoneInfo(task.timezone or "UTC")
    tomorrow = now.astimezone(zone).date() + timedelta(days=1)
    if task.due_at is not None:
        clock = task.due_at.astimezone(zone).timetz().replace(tzinfo=None)
        return datetime.combine(tomorrow, clock, tzinfo=zone), None
    return None, tomorrow


async def pause_task(task_id: int, *, expected_version: int, comment: str, pause_schedule: bool = True):
    """Pause a task with a comment and optional schedule suspension."""
    return await task_service.pause(task_id, expected_version, comment, pause_schedule=pause_schedule)


async def _discard_dialog(task_id: int) -> None:
    """Drop the task's conversations after work ended, in their own transaction.

    Closing through a quick action bypasses the confirmed closure command, so
    it has to remove the dialog itself; a closed task must not keep one.
    """
    from app.core.database import async_session_maker
    from app.services.task_chat import discard_task_conversations

    async with async_session_maker() as session, session.begin():
        await discard_task_conversations(session, task_id)


async def quick_action(task_id: int, *, operation: str, expected_version: int | None = None, now=None) -> str:
    """Execute a quick command from the task card listbox menu or management tab."""
    from app.services.planner.canonical_tasks import UpdateTask

    task = await task_service.get(task_id)
    version = expected_version if (expected_version and expected_version > 0) else task.version

    if operation == "close":
        if task.status in OPEN_STATUSES:
            await task_service.complete(task_id, version)
            await _discard_dialog(task_id)
        return "✓ Задача закрыта"

    if operation == "postpone":
        new_due_at, new_due_date = tomorrow_deadline(task, now=now or datetime.now(timezone.utc))
        await reschedule(
            task_id,
            expected_version=version,
            due_at=new_due_at,
            due_date=new_due_date,
            timezone_name=task.timezone or "UTC",
        )
        return "✓ Срок задачи перенесён на завтра"

    if operation in {"start", "resume"}:
        await task_service.resume(task_id, version)
        return "✓ Задача возобновлена"

    if operation == "todo":
        if task.status in OPEN_STATUSES and task.status != "todo":
            await task_service.update(
                task_id,
                UpdateTask(expected_version=version, scope="occurrence", status="todo"),
            )
        return "✓ Задача возвращена в статус «Ожидает»"

    if operation == "cancel":
        if task.status in OPEN_STATUSES:
            await task_service.update(
                task_id,
                UpdateTask(expected_version=version, scope="occurrence", status="cancelled"),
            )
            await _discard_dialog(task_id)
        return "✓ Задача отменена"

    raise ValueError("invalid_quick_action")


__all__ = [
    "card",
    "can_manage_tasks",
    "create_task",
    "may_edit_plan",
    "members",
    "pending_decisions",
    "quick_action",
    "reschedule",
    "set_schedule",
    "task_cards_by_ids",
    "task_list",
    "tomorrow_deadline",
]


async def _can_cancel_run(session, row, identity) -> bool:
    return (
        ("plannertask", ActionType.UPDATE) in workspace_grants(identity[2])
        and has_permission(get_current_user(), "plannertask", ActionType.UPDATE)
        and await task_service.can_run(session, row, identity)
    )


async def run_history(task_id):
    """The polling endpoint and initial card use exactly the same task visibility gate."""
    from app.core.config import settings
    from app.models import Job
    from app.services.file_workspace.disk_create import disk_create_runs
    from app.services.task_run_results import visible_effect_decision
    from app.web.task_progress import canonical_run_progress

    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.VIEW)
        row = await task_service._task(session, task_id, identity)
        runs = list(
            await session.scalars(
                select(TaskRun)
                .where(
                    TaskRun.tenant_id == row.tenant_id,
                    TaskRun.task_id == row.id,
                    TaskRun.admitted_inputs_encrypted != "",
                )
                .order_by(case((TaskRun.status.in_(("pending", "running")), 0), else_=1), TaskRun.id.desc())
                .limit(settings.TASK_RUN_HISTORY_LIMIT)
            )
        )
        jobs = {
            job.id: job
            for job in await session.scalars(
                select(Job).where(
                    Job.tenant_id == row.tenant_id,
                    Job.id.in_([run.job_id for run in runs if run.job_id]),
                )
            )
        }
        can_cancel = any(run.status in {"pending", "running"} for run in runs) and await _can_cancel_run(
            session, row, identity
        )
        from app.services.task_search_summary import run_search_summaries

        batches = await run_search_summaries(session, row, identity, runs)
        creatable = await disk_create_runs(session, row, identity, runs, jobs)
        receipts = []
        for run in runs:
            receipt = canonical_run_progress(run, jobs.get(run.job_id))
            receipt["task_id"] = row.id
            if run.id in creatable:
                receipt["can_create_disk_file"] = True
            receipt["search"] = batches.get(run.id)
            receipt["search_report"] = (receipt["search"] or {}).get("report")
            receipt["can_cancel"] = can_cancel and run.status in {"pending", "running"}
            # Bounded failure explanation (title/message/hint) from the same
            # wording the live modal and notification use. Never raw provider
            # data: run_outcome only reads the bounded result fields.
            outcome = run_outcome(run, own_run=run.principal_id == identity[1])
            receipt["outcome"] = {
                "tone": outcome.get("tone", ""),
                "title": outcome.get("title", ""),
                "message": outcome.get("message", ""),
                "hint": outcome.get("hint", ""),
            }
            if decision := await visible_effect_decision(session, run, identity):
                receipt["effect_decision"] = decision
            receipts.append(receipt)
        return receipts


async def run_status(task_id, run_id):
    """One authorized run with the same phases as the history card."""
    from app.models import Job
    from app.services.task_run_outcomes import run_outcome
    from app.web.task_progress import canonical_run_progress

    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.VIEW)
        row = await task_service._task(session, task_id, identity)
        run = await session.scalar(
            select(TaskRun).where(
                TaskRun.tenant_id == row.tenant_id,
                TaskRun.task_id == row.id,
                TaskRun.id == run_id,
            )
        )
        if run is None:
            raise ValueError("run_unavailable")
        job = None
        if run.job_id:
            job = await session.scalar(select(Job).where(Job.tenant_id == row.tenant_id, Job.id == run.job_id))
        from app.services.task_search_summary import run_search_summaries

        receipt = canonical_run_progress(run, job)
        receipt["search"] = (await run_search_summaries(session, row, identity, [run])).get(run.id)
        outcome = run_outcome(run, own_run=run.principal_id == identity[1])
        can_cancel = run.status in {"pending", "running"} and await _can_cancel_run(session, row, identity)
        stored_id, status, title = row.id, run.status, row.title_encrypted
    return {
        "task_id": stored_id,
        "task_title": title,
        "task_url": f"/web/tasks/{stored_id}",
        "run_id": run_id,
        "status": status,
        "terminal": status not in {"pending", "running"},
        "can_cancel": can_cancel,
        "cancel_url": f"/web/tasks/{stored_id}/runs/{run_id}/cancel",
        "receipt": receipt,
        "outcome": outcome,
    }
