"""Personal unread material across *current web memberships*, without changing the selected workspace.

The window is the first verified successful completion of the canonical execution job for a
completed run, not admission, the last login, a row update, or the discovery/publication time
of an artifact. A retry can complete a formerly admitted run; replay cannot refresh it again.
Only current, material result references qualify. Never summarize raw run counts or payloads.
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import get_current_user, permission_scope
from app.core.pii import PIIError
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.models import Job, Tenant, TenantUser
from app.models.planner import Task, TaskRun, today_result_reads
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import task_service
from app.services.task_run_admission import CANONICAL_JOB_TYPE
from app.services.task_run_correspondence import visible_message_groups, visible_triage_results
from app.services.task_run_crm import visible_crm_results
from app.services.task_run_results import visible_artifacts
from app.services.workspace.task_run_window import ORIGIN_LABELS
from app.types import ActionType

MAX_WORKSPACES = 16
CANDIDATES_PER_WINDOW = 24
MAX_ITEMS = 12
FRESH = timedelta(hours=24)
HISTORY = timedelta(days=30)


def _viewer(request):
    actor = get_current_user()
    web = getattr(request.state, "web_user", None)
    active = getattr(request.state, "tenant_id", None)
    if (
        is_bypass()
        or actor is None
        or not actor.is_active
        or getattr(web, "id", None) != actor.id
        or type(active) is not int
        or active <= 0
        or current_tenant_id() != active
    ):
        return None
    return actor


async def personal_workspaces(request):
    """Ordered candidates for *this user only*. Always re-authorize before projecting data."""
    actor = _viewer(request)
    if actor is None:
        raise PermissionError("web_member_required")
    selected = request.state.tenant_id
    async with async_session_maker() as session:
        memberships = list(
            await session.execute(
                select(Tenant.id, Tenant.name)
                .join(TenantUser, TenantUser.tenant_id == Tenant.id)
                .where(
                    TenantUser.user_id == actor.id,
                    TenantUser.channel == "web",
                    TenantUser.is_active.is_(True),
                    Tenant.is_active.is_(True),
                )
                .order_by((Tenant.id == selected).desc(), Tenant.id)
                .limit(MAX_WORKSPACES + 1)
            )
        )
    return memberships[:MAX_WORKSPACES], len(memberships) > MAX_WORKSPACES


@asynccontextmanager
async def personal_workspace_member(session, request, workspace_id):
    actor = _viewer(request)
    if actor is None or type(workspace_id) is not int or workspace_id < 1:
        raise PermissionError("web_member_required")
    # Scope alone is not authority. Do not carry the active workspace's role, a
    # privileged context, or the workspace-switching session cookie across tenants.
    with tenant_scope(workspace_id), permission_scope(actor):
        identity = await task_service._actor(session, ActionType.VIEW, member_channel="web")
        with permission_scope(actor, member_grants=workspace_grants(identity[2])):
            if not task_service.action_allowed(identity, ActionType.VIEW):
                raise PermissionError("task_view_denied")
            yield identity


def _candidates(identity, *, run_id=None, window=None):
    tenant, actor, role = identity
    # A failed first Job can be replaced without changing TaskRun.job_id. Resolve
    # the canonical FK, tenant, job type, committed worker outcome and terminal time.
    finished = (
        select(func.min(Job.finished_at))
        .where(
            Job.tenant_id == tenant,
            Job.task_run_id == TaskRun.id,
            Job.job_type == CANONICAL_JOB_TYPE,
            Job.status == "done",
            Job.result["status"].as_string() == "done",
            Job.finished_at.is_not(None),
        )
        .correlate(TaskRun)
        .scalar_subquery()
    )
    query = (
        select(TaskRun, Task.title_encrypted, finished.label("finished_at"))
        .join(Task, (Task.tenant_id == TaskRun.tenant_id) & (Task.id == TaskRun.task_id))
        .where(
            TaskRun.tenant_id == tenant,
            TaskRun.status == "done",
            TaskRun.admitted_inputs_encrypted != "",
            TaskRun.result.is_not(None),
            task_service.visibility(actor, role),
        )
    )
    if run_id is not None:
        return query.where(TaskRun.id == run_id, finished.is_not(None))
    low, high = window
    seen = select(today_result_reads.c.run_id).where(
        today_result_reads.c.tenant_id == tenant,
        today_result_reads.c.user_id == actor,
        today_result_reads.c.run_id == TaskRun.id,
    )
    return (
        query.where(finished > low, finished <= high, ~seen.exists())
        .order_by(finished.desc(), TaskRun.id.desc())
        .limit(CANDIDATES_PER_WINDOW)
    )


async def _visible_material(session, run, identity):
    refs = (run.result or {}).get("artifacts", {})
    if not isinstance(refs, dict) or not refs or not all(isinstance(group, list) for group in refs.values()):
        return False
    records = [ref for group in refs.values() for ref in group]
    if not all(isinstance(ref, dict) and isinstance(ref.get("kind"), str) for ref in records):
        return False
    kinds = {ref["kind"] for ref in records}
    # A source-less historical digest cannot establish provenance: an empty
    # set being a subset of visible source IDs is not proof of read authority.
    unpinned_digests = {ref.get("id") for ref in records if ref["kind"] == "digest" and not ref.get("source_ids")}
    for item in await visible_artifacts(session, run, identity):
        kind = item["kind"]
        if kind in {"analysis", "collected"} or (
            kind == "web_analysis" and isinstance(item.get("summary"), str) and item["summary"].strip()
        ):
            return True
        if kind == "digest" and item["id"] not in unpinned_digests and item.get("summary"):
            return True
    if "message_group" in kinds and await visible_message_groups(session, run, identity):
        return True
    if "triage_thread" in kinds and (await visible_triage_results(session, run, identity))["items"]:
        return True
    if "crm_connection_result" in kinds:
        crm = await visible_crm_results(session, run, identity)
        return any(item.get("count", 0) > 0 for item in crm["connections"])
    # A coverage/status-only row, a preview, or a calendar count without
    # an individually authorized material result does not produce a feed item.
    return False


async def _can_show(session, run, identity):
    try:
        if not await _visible_material(session, run, identity):
            return False
        from app.services.workspace.task_results_view import selected_run_displayed

        # Align the feed and seen write with material actually renderable by the authorized results view.
        return await selected_run_displayed(session, identity, run.task_id, run.id)
    except (PIIError, ExecutionPlanError, PermissionError, ValueError, KeyError, TypeError, AttributeError):
        # Unsupported, corrupt or superseded provenance is not public data.
        return False


async def _window(session, identity, label, selected, low, high, *, probe=False):
    items = []
    for run, title, finished in await session.execute(_candidates(identity, window=(low, high))):
        if await _can_show(session, run, identity):
            items.append(
                {
                    "workspace_id": identity[0],
                    "workspace_label": label,
                    "run_id": run.id,
                    "task_id": run.task_id,
                    "title": title,
                    "origin_label": ORIGIN_LABELS["schedule" if run.trigger_id is not None else "manual"],
                    "finished_at": finished,
                    "href": f"/web/tasks/{run.task_id}/results" if selected == identity[0] else None,
                }
            )
            if probe or len(items) == MAX_ITEMS:
                break
    return items


async def personal_fresh_feed(request, *, older=False):
    """Read-only; opening Today must not acknowledge even one result."""
    result = {
        "items": [],
        "window_label": "Завершены от 1 до 30 дней назад" if older else "Завершены за последние 24 часа",
        "status": "unavailable",
        "has_older": False,
        "scope_note": f"До {CANDIDATES_PER_WINDOW} последних завершённых запусков на пространство за период; "
        f"показано не более {MAX_ITEMS} доступных результатов.",
    }
    actor = _viewer(request)
    if actor is None:
        return result
    now = datetime.now(timezone.utc)
    recent, past = now - FRESH, now - HISTORY
    selected = request.state.tenant_id
    try:
        memberships, truncated = await personal_workspaces(request)
    except (PermissionError, SQLAlchemyError):
        return result

    failed = 0
    completed = 0
    for workspace_id, label in memberships:
        try:
            async with (
                async_session_maker() as session,
                session.begin(),
                personal_workspace_member(session, request, workspace_id) as who,
            ):
                items = await _window(session, who, label, selected, *((past, recent) if older else (recent, now)))
                more = (
                    not older
                    and not result["has_older"]
                    and await _window(session, who, label, selected, past, recent, probe=True)
                )
            result["items"].extend(items)
            result["has_older"] = result["has_older"] or bool(more)
            completed += 1
        except PermissionError:
            continue  # membership revoked or cannot view tasks
        except SQLAlchemyError:
            failed += 1
    result["items"].sort(key=lambda item: (item["finished_at"], item["run_id"]), reverse=True)
    result["items"] = result["items"][:MAX_ITEMS]
    if failed and not completed:
        return result
    result["status"] = "partial" if failed or truncated else "ok"
    return result


async def mark_result_seen(request, workspace_id, run_id, *, task_id=None):
    """Mark one authorized run. Re-check access even on an idempotent repeat.

    False means concealed/missing. A storage failure propagates to the caller to
    report unavailable, not success. No notification, task edit or provider I/O.
    When task_id is supplied, the selected run must belong to that exact task.
    """
    actor = _viewer(request)
    if actor is None or any(type(value) is not int or value < 1 for value in (workspace_id, run_id)):
        return False
    if task_id is not None and (type(task_id) is not int or task_id < 1):
        return False
    try:
        async with (
            async_session_maker() as session,
            session.begin(),
            personal_workspace_member(session, request, workspace_id) as who,
        ):
            row = (await session.execute(_candidates(who, run_id=run_id))).first()
            if (
                row is None
                or (task_id is not None and row[0].task_id != task_id)
                or not await _can_show(session, row[0], who)
            ):
                return False
            await session.execute(
                insert(today_result_reads)
                .values(tenant_id=workspace_id, user_id=actor.id, run_id=run_id)
                .on_conflict_do_nothing(index_elements=["tenant_id", "user_id", "run_id"])
            )
    except PermissionError:
        return False
    return True
