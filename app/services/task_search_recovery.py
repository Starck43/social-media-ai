"""Scheduled social collection holds. No provider requests, credentials or job replay here."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select

from app.core.permissions import get_current_user, has_permission
from app.core.tenant_context import current_tenant_id, is_bypass
from app.models.identity.user_credential import UserCredential
from app.models.planner import Task, TaskRun, TaskTrigger
from app.models.planner.execution_plan import TaskPlanRevision
from app.services.planner.canonical_tasks import task_service
from app.services.social.vk_connections import vk_subject_digest
from app.types import ActionType


@dataclass(frozen=True)
class SearchNotice:
    task_id: int
    provider: str
    reason: str
    connection_id: int | None
    progress: str | None = None
    run_id: int | None = None
    revision: int | None = None
    can_continue: bool = False
    can_skip: bool = False
    title: str | None = None


def _latest_revision(tenant_id):
    return (
        select(func.max(TaskPlanRevision.revision))
        .where(TaskPlanRevision.tenant_id == tenant_id, TaskPlanRevision.task_id == Task.id)
        .correlate(Task)
        .scalar_subquery()
    )


def _owner_holds(tenant_id, user_id, role):
    return (
        select(Task.id, TaskTrigger.search_hold)
        .join(TaskTrigger, and_(TaskTrigger.tenant_id == Task.tenant_id, TaskTrigger.task_id == Task.id))
        .where(
            Task.tenant_id == tenant_id,
            task_service.visibility(user_id, role),
            Task.paused_at.is_(None),
            Task.status.not_in(("done", "cancelled")),
            Task.owner_user_id == user_id,
            TaskTrigger.revision == _latest_revision(tenant_id),
            TaskTrigger.enabled.is_(False),
            TaskTrigger.search_hold.is_not(None),
        )
        .order_by(Task.id)
    )


async def has_live_recovery(session, run, recipient):
    """Only the same failed run's visible, current owner hold replaces its bell event."""
    from app.core.permissions import permission_scope
    from app.models import User

    if not recipient or recipient != run.principal_id or current_tenant_id() != run.tenant_id or is_bypass():
        return False
    user = await session.get(User, recipient)
    if not user:
        return False
    try:
        with permission_scope(user):
            identity = await task_service._actor(session, ActionType.VIEW, member_channel="web")
    except PermissionError:
        return False
    match = await session.execute(
        _owner_holds(run.tenant_id, recipient, identity[2]).where(
            Task.id == run.task_id,
            TaskTrigger.id == run.trigger_id,
            TaskTrigger.revision == run.revision,
            TaskTrigger.principal_id == recipient,
        )
    )
    row = match.one_or_none()
    hold = row.search_hold if row else {}
    return (
        hold.get("reason") in ("reconnect", "support")
        and hold.get("run_id") == run.id
        and hold.get("revision") == run.revision
        and hold.get("principal") == recipient
    )


async def search_notices(session, *, tenant_id: int, user_id: int) -> list[SearchNotice]:
    """Never offer a personal renewal to another member, even a workspace manager."""
    actor = get_current_user()
    if (
        is_bypass()
        or current_tenant_id() != tenant_id
        or actor is None
        or actor.id != user_id
        or not has_permission(actor, "plannertask", ActionType.VIEW)
    ):
        return []
    try:
        identity = await task_service._actor(session, ActionType.VIEW, member_channel="web")
    except PermissionError:
        return []
    latest = _latest_revision(tenant_id)
    rows = await session.execute(_owner_holds(tenant_id, user_id, identity[2]))
    notices = []
    rows = rows.all()
    # The existing VK login dialog replaces the newest active token. Never
    # steer it to an unrelated row or a different personal account.
    current = {}
    if any(hold.get("reason") == "reconnect" for _, hold in rows):
        newest = await session.scalar(
            select(UserCredential.id)
            .where(
                UserCredential.user_id == user_id,
                UserCredential.platform == "vk",
                UserCredential.kind == "user_token",
                UserCredential.is_active.is_(True),
            )
            .order_by(
                func.coalesce(UserCredential.updated_at, UserCredential.created_at).desc(), UserCredential.id.desc()
            )
            .limit(1)
        )
        current = await _vk_sessions(session, user_id, [newest]) if newest else {}
    for task_id, hold in rows:
        provider = hold.get("provider")
        if provider not in ("vk", "telegram", "max"):
            provider = "social"
        token = current.get(str(hold.get("connection_id")))
        reconnect = bool(
            provider == "vk"
            and hold.get("reason") == "reconnect"
            and token
            and token["subject"] == hold.get("subject")
            and token["login"] == hold.get("login")
        )
        notices.append(
            SearchNotice(
                task_id,
                provider,
                "reconnect" if reconnect else "limit" if hold.get("reason") == "limit" else "support",
                hold.get("connection_id") if reconnect else None,
            )
        )
    from app.models.planner.task_run import TaskSearchBatch
    from app.services.task_search_batches import WAIT, report

    newest_batch = (
        select(func.max(TaskSearchBatch.run_id))
        .where(
            TaskSearchBatch.tenant_id == tenant_id,
            TaskSearchBatch.task_id == Task.id,
            TaskSearchBatch.revision == latest,
        )
        .correlate(Task)
        .scalar_subquery()
    )
    # A manual schedule stop clears the hold but keeps the partial run in history.
    # An uncertain worker outcome requires review even without a limit hold.
    held = (
        select(TaskTrigger.id)
        .where(
            TaskTrigger.id == TaskRun.trigger_id,
            TaskTrigger.tenant_id == TaskSearchBatch.tenant_id,
            TaskTrigger.task_id == TaskSearchBatch.task_id,
            TaskTrigger.revision == TaskSearchBatch.revision,
            TaskTrigger.principal_id == TaskSearchBatch.principal_id,
            TaskTrigger.enabled.is_(False),
            TaskTrigger.search_hold["reason"].as_string() == "limit",
        )
        .exists()
    )
    batches = await session.execute(
        select(TaskSearchBatch, Task, TaskRun)
        .join_from(
            TaskSearchBatch, Task, and_(Task.id == TaskSearchBatch.task_id, Task.tenant_id == TaskSearchBatch.tenant_id)
        )
        .join_from(
            TaskSearchBatch,
            TaskRun,
            and_(
                TaskRun.id == TaskSearchBatch.run_id,
                TaskRun.tenant_id == TaskSearchBatch.tenant_id,
                TaskRun.task_id == Task.id,
            ),
        )
        .where(
            Task.tenant_id == tenant_id,
            task_service.visibility(user_id, identity[2]),
            Task.paused_at.is_(None),
            Task.status.not_in(("done", "cancelled")),
            TaskSearchBatch.run_id == newest_batch,
            TaskSearchBatch.snapshot["scheduled"].as_boolean().is_(True),
            or_(TaskSearchBatch.status == "review", and_(TaskSearchBatch.status.in_((*WAIT, "automatic")), held)),
            (TaskSearchBatch.principal_id == user_id) | (Task.owner_user_id == user_id),
        )
        .order_by(Task.id, TaskSearchBatch.run_id.desc())
    )
    from app.services.task_search_summary import run_search_summaries

    for batch, task, run in batches:
        notices = [notice for notice in notices if notice.task_id != batch.task_id]
        automatic = batch.status == "automatic" or (
            batch.status == "daily" and batch.snapshot["budget"].get("automatic")
        )
        if automatic and not batch.snapshot.get("auto_blocked"):
            continue
        view = (await run_search_summaries(session, task, identity, [run])).get(batch.run_id)
        if not view:
            continue
        progress = report(batch)
        if batch.status != "review":
            counts = batch.snapshot["counts"]
            progress = (
                f"За запуск просмотрено {counts['scanned']} · сохранено уникальных {counts['saved']}. {view['reason']}"
            )
        notices.append(
            SearchNotice(
                batch.task_id,
                "social",
                "limit",
                None,
                progress,
                batch.run_id,
                batch.revision,
                bool(view.get("can_continue")),
                bool(view.get("skip")),
                task.title_encrypted[:120],
            )
        )
    return notices


def is_scheduled_search(plan):
    return plan.trigger.type == "schedule" and is_social_search(plan)


def is_social_search(plan):
    if plan.dry_run:
        return False
    social = plan.social_plan or {}
    for step in plan.steps:
        if step.operation != "social.collect":
            continue
        parameters = step.parameters or {}
        collection = parameters.get("collection") or social.get("collection") or {}
        if (
            step.window
            or any(
                binding.name in step.bindings and binding.capability == "vk.posts.search"
                for binding in getattr(plan, "bindings", ())
            )
            or parameters.get("window")
            or social.get("window")
            or collection.get("date_window")
            or collection.get("queries")
            or (collection.get("discovery") or {}).get("queries")
            or social.get("source_scope") == "discovery"
        ):
            return True
    return False


def _vk_pins(plan):
    names = {name for step in plan.steps if step.operation == "social.collect" for name in step.bindings}
    pins = {
        pin.credential_id
        for binding in plan.bindings
        if binding.name in names and (pin := binding.selection().vk_access) is not None and pin.mode == "user"
    }
    social = (plan.social_plan or {}).get("vk_access") or {}
    if social.get("mode") == "user":
        pins.add(social["credential_id"])
    return pins


async def _vk_sessions(session, principal_id, pins, *, lock=False):
    """Compare the personal subject and login event, never a token or timestamp alone."""
    if not pins:
        return {}
    statement = select(UserCredential.id, UserCredential.expires_at, UserCredential.meta).where(
        UserCredential.user_id == principal_id,
        UserCredential.platform == "vk",
        UserCredential.kind == "user_token",
        UserCredential.id.in_(pins),
        UserCredential.is_active.is_(True),
    )
    if lock:
        statement = statement.order_by(UserCredential.id).with_for_update(read=True)
    rows = await session.execute(statement)
    result = {}
    for pin, expiry, meta in rows:
        meta = meta if isinstance(meta, dict) else {}
        subject = vk_subject_digest(meta)
        if subject is None:
            continue
        result[str(pin)] = {
            "subject": subject,
            "login": meta.get("oauth_login"),
            "expired": bool(expiry and expiry <= datetime.now(timezone.utc)),
        }
    return result


async def _connection_owner(session, trigger):
    from app.models.planner import Task

    return await session.scalar(
        select(Task.owner_user_id).where(Task.tenant_id == trigger.tenant_id, Task.id == trigger.task_id)
    )


async def search_snapshot(session, trigger, plan, occurrence, *, admission=False, reconnect=None):
    from app.services.execution_plan_contracts import ExecutionPlanError
    from app.services.task_run_social import scheduled_search_start

    pins = _vk_pins(plan)
    # Hold only the final metadata snapshot through receipt commit. A VK
    # refresh restarts this entire transaction before any outbound request.
    live = await _vk_sessions(session, await _connection_owner(session, trigger), pins, lock=admission)
    if admission and set(live) != {str(pin) for pin in pins}:
        raise ExecutionPlanError("resource_unavailable")
    if reconnect is not None:
        pin, verified = reconnect
        if live.get(pin) != verified:
            raise ExecutionPlanError("resource_unavailable")
    if trigger.search_from is None:
        trigger.search_from = scheduled_search_start(plan, occurrence)
    return {"from": trigger.search_from.isoformat(), "vk": live}


async def worker_binding_current(session, run, task, search):
    from app.services.task_execution_plans import execution_plan_service

    stored = await execution_plan_service._revision(session, task)
    if (
        task.paused_at
        or stored is None
        or stored.revision != run.revision
        or stored.scheduled_principal_id not in (run.principal_id, task.owner_user_id)
    ):
        return False
    if await session.scalar(_run_trigger(run).with_only_columns(TaskTrigger.id)) is None:
        return False
    pins = search["vk"]
    live = await _vk_sessions(session, task.owner_user_id, [int(pin) for pin in pins])
    return all(live.get(pin, {}).get("subject") == value["subject"] for pin, value in pins.items())


async def hold_search(session, trigger, plan, occurrence, error, *, search=None, unsafe=False):
    search = search or await search_snapshot(session, trigger, plan, occurrence)
    provider = getattr(error, "provider", None) or getattr(error, "auth_provider", None)
    pins = _vk_pins(plan)
    if not provider:
        providers = {binding.capability.split(".")[0] for binding in plan.bindings}
        providers.update((plan.social_plan or {}).get("platforms") or ())
        provider = next(iter(providers)) if len(providers) == 1 else "social"
    hold = {
        "reason": "support",
        "provider": provider if provider in ("vk", "telegram", "max") else "social",
        "revision": trigger.revision,
        "principal": trigger.principal_id,
    }
    if str(error) == "social_collection_limit" and not unsafe:
        hold["reason"] = "limit"
    elif provider == "vk" and not unsafe:
        pin = getattr(error, "connection_id", None) or (next(iter(pins)) if len(pins) == 1 else None)
        live = await _vk_sessions(session, await _connection_owner(session, trigger), pins)
        if pin is None:
            expired = [int(key) for key, value in live.items() if value["expired"]]
            pin = expired[0] if len(expired) == 1 else None
        previous = search["vk"].get(str(pin))
        reason = str(error).split(":")[-1]
        current = live.get(str(pin))
        same_account = previous and current and current["subject"] == previous["subject"]
        if (
            same_account
            and reason != "vk_access_connection_changed"
            and (
                current["expired"]
                or reason
                in {
                    "reauth_required",
                    "reauthorization_required",
                    "vk_selected_authorization_error",
                    "vk_access_connection_expired",
                    "connection_expired",
                    "authorization_required",
                }
            )
        ):
            hold.update(reason="reconnect", connection_id=pin, subject=previous["subject"], login=previous["login"])
    trigger.enabled, trigger.next_due_at, trigger.search_hold = False, None, hold
    if trigger.search_from is None:
        trigger.search_from = datetime.fromisoformat(search["from"])


async def verified_reconnect(session, trigger, plan):
    hold = trigger.search_hold or {}
    pin = hold.get("connection_id")
    if (
        hold.get("reason") != "reconnect"
        or hold.get("provider") != "vk"
        or hold.get("revision") != trigger.revision
        or hold.get("principal") != trigger.principal_id
        or pin not in _vk_pins(plan)
        or trigger.search_from is None
    ):
        return None
    live = (await _vk_sessions(session, await _connection_owner(session, trigger), [pin])).get(str(pin))
    if (
        not live
        or live["expired"]
        or live["subject"] != hold["subject"]
        or not live["login"]
        or live["login"] == hold["login"]
    ):
        return None
    return str(pin), live


def _run_trigger(run):
    return select(TaskTrigger).where(
        TaskTrigger.tenant_id == run.tenant_id,
        TaskTrigger.task_id == run.task_id,
        TaskTrigger.id == run.trigger_id,
        TaskTrigger.revision == run.revision,
        TaskTrigger.principal_id == run.principal_id,
        TaskTrigger.enabled.is_(True),
    )


async def hold_failed_step(session, run, plan, search, error):
    trigger = await session.scalar(_run_trigger(run).with_for_update())
    if trigger is None:
        return
    # A prior paid attempt or effect cannot be retried by creating a new run.
    from app.services.execution_plan_contracts import OPERATIONS

    steps = (run.result or {}).get("steps", {})
    unsafe = any(step.name in steps and OPERATIONS[step.operation].llm for step in plan.steps)
    await hold_search(session, trigger, plan, run.occurrence_at, error, search=search, unsafe=unsafe)
    if trigger.search_hold and not unsafe:
        trigger.search_hold = {**trigger.search_hold, "run_id": run.id}


async def record_coverage(session, run):
    """Only advance a common contiguous prefix across all collection steps."""
    steps = run.result["steps"]
    reads = run.result["search_ready"]
    if not all(name in steps for name in reads):
        return
    marks = []
    for name in reads:
        rows = [item for item in steps[name].get("sources", []) if item.get("lane") == "scheduled_search"]
        if not rows or any(item.get("status") not in ("done", "pending") for item in rows):
            return
        marks.extend(rows)
    trigger = await session.scalar(_run_trigger(run).with_for_update())
    if trigger is None:
        return
    continuing = [datetime.fromisoformat(item["covered_to"]) for item in marks if not item.get("exhausted")]
    end = min(continuing) if continuing else max(datetime.fromisoformat(item["covered_to"]) for item in marks)
    if trigger.search_from is None or end <= trigger.search_from:
        return
    trigger.search_from = end
    if any(item["status"] == "pending" for item in marks):
        # A separate due identity, never a re-use of the previous receipt.
        trigger.next_due_at = max(run.occurrence_at + timedelta(microseconds=1), datetime.now(timezone.utc))
    else:
        from app.models.planner.task_run import TaskActivation

        active = await session.get(TaskActivation, (run.tenant_id, run.task_id))
        if active and active.scheduled and active.run_id == run.id:
            trigger.enabled, trigger.next_due_at = False, None
