"""One approved social search budget. Cursors and usage outlive queue receipts."""

import asyncio
import json
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.pii import decrypt_pii, encrypt_pii
from app.models.planner import Task, TaskRun
from app.models.planner.execution_plan import TaskPlanRevision
from app.models.planner.task_run import TaskSearchBatch
from app.models.tenancy.service_plan import SearchDailyUsage
from app.services.tenancy.service_plan_policy import SEARCH_COUNTERS, ServicePlanPolicyError, resolve_holder_context

current_batch = ContextVar("current_search_batch", default=None)
WAIT = ("more", "daily", "unknown", "policy")
ZERO = dict.fromkeys(SEARCH_COUNTERS, 0)


def _model_steps(plan):
    return sum(step.operation in ("social.analyze", "social.digest") for step in plan.steps)


def application_limits(plan):
    limit = min(settings.SOCIAL_BATCH_SCANNED, settings.SOCIAL_COLLECT_HARD_LIMIT, settings.SOCIAL_COLLECT_LIMIT)
    collection = [
        (step.parameters or {}).get("collection", {}) for step in plan.steps if step.operation == "social.collect"
    ]
    social = getattr(plan, "social_plan", None) or {}
    if social.get("collection"):
        collection.append(social["collection"])
    post_cap = min(
        [limit]
        + [c["limit"] for c in collection if c.get("limit")]
        + [step.max_items for step in plan.steps if step.operation == "social.collect" and step.max_items]
    )
    comments = min([limit] + [c["comments"]["total"] for c in collection if (c.get("comments") or {}).get("total")])
    return dict(
        requests=settings.SOCIAL_MAX_PAGES,
        scanned=limit,
        saved=post_cap,
        comments=comments,
        inputs=min(post_cap, settings.SOCIAL_BATCH_INPUTS),
    )


def _encode(cursor):
    return encrypt_pii(json.dumps(cursor, separators=(",", ":")))


def _cursor(row):
    return json.loads(decrypt_pii(row.cursor_encrypted))


async def latest(session, task, revision, *, lock=False):
    statement = (
        select(TaskSearchBatch)
        .where(
            TaskSearchBatch.tenant_id == task.tenant_id,
            TaskSearchBatch.task_id == task.id,
            TaskSearchBatch.revision == revision,
        )
        .order_by(TaskSearchBatch.run_id.desc())
        .limit(1)
    )
    return await session.scalar(statement.with_for_update() if lock else statement)


async def _day(session, holder, day, *, lock):
    if lock:
        await session.execute(
            insert(SearchDailyUsage).values(holder_id=holder, day=day, usage={}).on_conflict_do_nothing()
        )
    statement = select(SearchDailyUsage).where(SearchDailyUsage.holder_id == holder, SearchDailyUsage.day == day)
    return await session.scalar(statement.with_for_update() if lock else statement)


def _plus(values, delta, sign=1):
    return {key: values.get(key, 0) + sign * delta[key] for key in SEARCH_COUNTERS}


def _account(usage, task_id, delta, sign=1):
    task_key = str(task_id)
    return {**usage, **{key: _plus(usage.get(key, {}), delta, sign) for key in ("total", task_key)}}


async def _options(session, task, revision):
    # A query editor can reset coverage but cannot remove the payer's ceilings.
    # Automatic continuation always requires fresh owner consent on a new revision.
    stored = (
        await session.execute(
            select(TaskPlanRevision.revision, TaskPlanRevision.search_options)
            .where(
                TaskPlanRevision.task_id == task.id,
                TaskPlanRevision.tenant_id == task.tenant_id,
                TaskPlanRevision.revision <= revision,
                TaskPlanRevision.search_options.is_not(None),
            )
            .order_by(TaskPlanRevision.revision.desc())
            .limit(1)
        )
    ).first()
    if not stored or stored.search_options.get("owner") != task.owner_user_id:
        return {}
    if stored.revision != revision:
        return {**stored.search_options, "automatic": False}
    return stored.search_options


async def allowance(session, task, revision, actor_id, plan, *, reserve=False, now=None, previous=None):
    """All sponsor workspaces serialize on a UTC date, never on a caller's timezone."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    opts = await _options(session, task, revision)
    holder, policy = task.owner_user_id, None
    if settings.USER_SERVICE_PLANS_ENABLED:
        ctx = await resolve_holder_context(session, task.tenant_id, actor_id, now=now, lock_holder=reserve)
        holder, policy = ctx.plan_holder_user_id, ctx.policy.search
        if policy is None or holder != task.owner_user_id:
            raise ServicePlanPolicyError("search_policy_unavailable")
    if not holder:
        raise ServicePlanPolicyError("missing_plan_holder")
    daily = await _day(session, holder, now.date(), lock=reserve)
    usage = daily.usage if daily else {}
    ceiling = application_limits(plan)
    limits, available = {}, {}
    for key, cap in ceiling.items():
        if policy:
            cap = min(cap, policy.batch[key])
        if key in opts:
            cap = min(cap, opts[key])
        remaining = []
        if policy:
            remaining.append(policy.daily[key] - usage.get("total", {}).get(key, 0))
        if key == "scanned" and "daily" in opts:
            remaining.append(opts["daily"] - usage.get(str(task.id), {}).get(key, 0))
        if previous:
            cap = min(cap, previous["left"][key])
        available[key] = max(0, min(remaining)) if remaining else None
        limits[key] = min(cap, available[key]) if remaining else cap
    automatic = bool(
        policy
        and policy.automatic
        and opts.get("automatic")
        and opts.get("daily")
        and opts.get("owner") == task.owner_user_id == holder
    )
    required = ["scanned", "requests", "saved"]
    analyses = _model_steps(plan)
    if analyses:
        required.insert(0, "inputs")
        # Never move past a selected post whose model input would be discarded.
        limits["saved"] = min(limits["saved"], limits["inputs"] // analyses)
    limits["saved"] = min(limits["saved"], limits["scanned"] + limits["comments"])
    blocked = next((k for k in required if not limits[k]), None)
    if reserve and not blocked:
        daily.usage = _account(daily.usage, task.id, limits)
    return dict(
        limits=limits,
        daily=available,
        plan_daily=dict(policy.daily) if policy else {},
        task_daily=opts.get("daily"),
        status=("daily" if available[blocked] == 0 else "policy") if blocked else None,
        holder=holder,
        automatic=automatic,
        eligible=bool(policy and policy.automatic and task.owner_user_id == holder),
        reset=(now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).isoformat(),
        day=now.date().isoformat(),
        seconds=previous["seconds"] if previous else settings.SOCIAL_BATCH_SECONDS,
        policy=[ctx.plan_code, ctx.plan_policy_version] if policy else None,
    )


async def register(session, task, run, plan, search, parent_id, *, automatic=False):
    """Task locked by admission. A normal launch cannot consume an outstanding hold."""
    from app.services.task_run_admission import TaskRunAdmissionError
    from app.services.task_run_social import scheduled_search_start
    from app.services.task_search_recovery import _vk_pins, _vk_sessions

    pins = search["vk"] if search else await _vk_sessions(session, task.owner_user_id, _vk_pins(plan))
    subjects = {key: pin["subject"] for key, pin in pins.items()}
    previous = await latest(session, task, run.revision, lock=True)
    carry = previous and previous.status == "slice" and run.trigger_id
    approved = previous and previous.status == "approved" and run.trigger_id
    # The scheduler passes the exact parent after verifying the same-account
    # reconnect for a linked one-shot. Transfer its original bounded cursor.
    if run.trigger_id and parent_id is not None and (not previous or previous.run_id != parent_id):
        raise TaskRunAdmissionError("search_waiting")
    reconnect = run.trigger_id and parent_id is not None and previous.status == "failure"
    if reconnect or (
        previous and previous.status in (*WAIT, "stopped", "slice", "automatic", "running", "review", "approved")
    ):
        if reconnect:
            automatic = previous.snapshot["automatic"]
        if approved:
            automatic = previous.snapshot.get("auto_approval", False)
        if previous.status in ("stopped", "review", "running") or previous.principal_id != run.principal_id:
            raise TaskRunAdmissionError("search_waiting")
        if (
            not carry
            and not approved
            and previous.run_id != parent_id
            and not (automatic and previous.status == "automatic")
        ):
            raise TaskRunAdmissionError("search_waiting")
        parent_id = previous.run_id
        if previous.status == "automatic" or (automatic and previous.status == "daily"):
            previous.status = "approved"
        cursor = _cursor(previous)
        if cursor.get("vk") != subjects:
            raise TaskRunAdmissionError("resource_unavailable")
        if bool(previous.snapshot["scheduled"]) != bool(run.trigger_id):
            raise TaskRunAdmissionError("search_waiting")
        # Admission holds the task and parent locks. Move the sole encrypted
        # checkpoint with the child insert, so rollback restores the parent.
        previous.cursor_encrypted = _encode({"transferred_to": run.id})
    else:
        if parent_id is not None:
            raise TaskRunAdmissionError("search_waiting")
        start = search["from"] if search else scheduled_search_start(plan, run.effective_at).isoformat()
        cursor = {
            "from": start,
            "target": run.effective_at.isoformat(),
            "feeds": {},
            "seen": [],
            "vk": subjects,
        }
    snapshot = dict(
        scheduled=bool(run.trigger_id),
        automatic=bool(automatic and parent_id and not carry),
        start=cursor["from"],
        target=cursor["target"],
        counts=ZERO,
        # Carry only committed counters, never the private provider cursor.
        previous=previous.snapshot.get("window") if parent_id else ZERO,
        analyzed=0,
        carry=previous.snapshot["carry"] if carry else None,
    )
    session.add(
        TaskSearchBatch(
            run_id=run.id,
            tenant_id=task.tenant_id,
            task_id=task.id,
            revision=run.revision,
            principal_id=run.principal_id,
            parent_id=parent_id,
            status="pending",
            snapshot=snapshot,
            cursor_encrypted=_encode(cursor),
        )
    )


class Batch:
    def __init__(self, row, budget):
        self.row = row
        self.budget = budget
        self.cursor = _cursor(row)
        self.counts = ZERO.copy()
        self.settled = None
        self.seen = {tuple(value) for value in self.cursor["seen"]}
        self.feed = None
        self.started = asyncio.get_running_loop().time()
        self.reason = None
        self.recheck = None
        self.analyzed = 0
        self.selection_scope = None
        self.comment_capacity = 0
        self.comments_enabled = False
        self.replies = {}
        self.positions = {}
        self.discovery_key = ""
        self.pages = {}
        self.page_feed = None
        self.hard_limit = None

    async def record_page(self, *, feed, offset, size, total, returned, cursor):
        """Persist bounded telemetry only. Never publish a checkpoint before settlement."""
        page = self.pages.get("processed", 0) + 1
        if page == 1:
            self.page_feed = feed
            if total and total >= offset + returned and not (cursor and total <= offset + returned):
                remaining = total - offset
                capacity = min(self.left("scanned") + returned, (self.left("requests") + 1) * size)
                self.pages = {
                    "estimate": total,
                    "expected": (min(remaining, capacity) + size - 1) // size,
                    "overflow": remaining > min(capacity, self.left("saved")),
                    "capacity": capacity,
                }
        elif (
            self.page_feed is not feed
            or self.pages.get("estimate") != total
            or page > self.pages.get("expected", 0)
            or (cursor and total is not None and total <= offset + returned)
        ):
            # Counts from different feeds or shifted/short pages do not share a denominator.
            self.pages = {}
        self.pages["processed"] = page
        if self.recheck is None:
            return
        async with async_session_maker() as session, session.begin():
            row = await session.scalar(
                select(TaskSearchBatch)
                .where(
                    TaskSearchBatch.tenant_id == self.row.tenant_id,
                    TaskSearchBatch.run_id == self.row.run_id,
                    TaskSearchBatch.status == "running",
                )
                .with_for_update()
            )
            if row:
                row.snapshot = {**row.snapshot, "pages": self.pages, "received": self.counts["scanned"]}

    def left(self, key):
        return self.budget["limits"][key] - self.counts[key]

    def take(self, key, count):
        if count < 0 or count > self.left(key):
            self.stop()
        self.counts[key] += count

    def stop(self, reason="more"):
        from app.services.task_run_worker import TaskStepUnavailable

        self.reason = reason
        raise TaskStepUnavailable("social_collection_limit")

    def seconds(self):
        return self.budget["seconds"] - (asyncio.get_running_loop().time() - self.started)

    async def check(self):
        if self.seconds() <= 0:
            self.stop()
        if self.recheck:
            await self.recheck()
        now = datetime.now(timezone.utc)
        if now.date().isoformat() != self.budget["day"]:
            self.stop("daily")
        async with async_session_maker() as db:
            current = await db.scalar(
                select(TaskPlanRevision.revision)
                .where(TaskPlanRevision.task_id == self.row.task_id, TaskPlanRevision.tenant_id == self.row.tenant_id)
                .order_by(TaskPlanRevision.revision.desc())
                .limit(1)
            )
            if current != self.row.revision:
                self.stop("policy")
        if bool(self.budget["policy"]) != settings.USER_SERVICE_PLANS_ENABLED:
            self.stop("policy")
        if self.budget["policy"]:
            async with async_session_maker() as session:
                try:
                    ctx = await resolve_holder_context(session, self.row.tenant_id, self.row.principal_id, now=now)
                except ServicePlanPolicyError:
                    self.stop("policy")
                if (
                    ctx.plan_holder_user_id != self.budget["holder"]
                    or [ctx.plan_code, ctx.plan_policy_version] != self.budget["policy"]
                ):
                    self.stop("policy")

    async def request(self):
        await self.check()
        self.take("requests", 1)

    def parents(self, items):
        """Only selected, unique posts may trigger comments or durable writes."""
        from app.services.collection.planner import item_identity
        from app.services.monitoring.selection import SelectionScope, select_for_collection

        selected = select_for_collection(items, self.selection_scope or SelectionScope()).selected
        parents, local, fresh = [], set(), 0
        for item in selected:
            key = item_identity(item)
            if key is None or key in local or (key in self.seen and key[2] not in self.replies):
                continue
            if key not in self.seen and fresh == self.left("saved"):
                self.reason = "more"
                if progress := self.positions.get(item.get("external_id")):
                    self.feed.clear()
                    self.feed.update(progress)
                break
            local.add(key)
            parents.append(item)
            fresh += int(key not in self.seen)
            if self.comments_enabled:
                self.replies.setdefault(key[2], {})
        self.comment_capacity = self.left("saved") - fresh
        return parents


async def begin(run, plan):
    async with async_session_maker() as session, session.begin():
        row = await session.scalar(
            select(TaskSearchBatch)
            .where(TaskSearchBatch.tenant_id == run.tenant_id, TaskSearchBatch.run_id == run.id)
            .with_for_update()
        )
        if row is None or row.status != "pending":
            # Older admitted jobs have no approved search scope. A restarted worker
            # cannot repeat a reservation or an ambiguous provider/model dispatch.
            from app.services.task_run_worker import TaskRunStopped

            raise TaskRunStopped("task_step_outcome_requires_review")
        task = await session.get(Task, run.task_id)
        try:
            budget = await allowance(
                session, task, run.revision, run.principal_id, plan, reserve=True, previous=row.snapshot.get("carry")
            )
        except ServicePlanPolicyError:
            budget = {"status": "policy", "limits": ZERO, "seconds": 0}
        row.snapshot = {**row.snapshot, "budget": budget}
        row.status = "running"
        batch = Batch(row, budget)
        batch.reason = budget["status"]
        if row.snapshot["automatic"] and not budget.get("automatic"):
            batch.reason = "policy"
        return batch


async def interrupt(session, run, *, cancelled):
    """A cancelled first queue entry spent nothing. Never release a partial search."""
    row = await session.scalar(
        select(TaskSearchBatch)
        .where(
            TaskSearchBatch.tenant_id == run.tenant_id,
            TaskSearchBatch.run_id == run.id,
            TaskSearchBatch.status.in_(("pending", "running")),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        return
    if cancelled and row.status == "pending" and row.parent_id is None:
        row.status = "cancelled"
        return

    # Keep any reservation after an ambiguous dispatch. An approved continuation
    # carries unfinished work even before this particular worker has started.
    row.status = "stopped" if cancelled else "review"
    if run.trigger_id and cancelled:
        from app.services.task_search_recovery import _run_trigger

        trigger = await session.scalar(_run_trigger(run).with_for_update())
        if trigger:
            trigger.enabled, trigger.next_due_at = False, None


async def finish(session, run, batch, *, failed=False, limited=False):
    """Settle one run once under the queue claim. Unresolved attempts keep their reservation."""
    if batch is None:
        return
    row = await session.scalar(
        select(TaskSearchBatch)
        .where(TaskSearchBatch.tenant_id == run.tenant_id, TaskSearchBatch.run_id == run.id)
        .with_for_update()
    )
    if row.status != "running":
        return
    budget = batch.budget
    left = {key: batch.left(key) for key in SEARCH_COUNTERS}
    if not budget["status"]:
        usage = await _day(session, budget["holder"], datetime.fromisoformat(budget["day"]).date(), lock=True)
        usage.usage = _account(usage.usage, run.task_id, left, -1)
    steps = (run.result or {}).get("steps", {})
    marks = [
        item for step in steps.values() for item in step.get("sources", []) if item.get("lane") == "scheduled_search"
    ]
    pending = any(item.get("status") == "pending" for item in marks)
    status = "failure" if failed and not limited else batch.reason or "complete"
    carry = None
    if not failed and not batch.reason and marks:
        ends = [item["covered_to"] for item in marks if not item.get("exhausted")]
        batch.cursor["from"] = min(ends) if ends else max(item["covered_to"] for item in marks)
        batch.cursor["feeds"] = {}
        batch.cursor.pop("discovery", None)
        if pending:
            if batch.seconds() > 0 and all(left[k] for k in ("requests", "scanned", "saved")) and run.trigger_id:
                status, carry = "slice", dict(left=left, seconds=batch.seconds())
            else:
                status = "more"
    if failed and any(step.get("status") == "started" for step in steps.values()):
        status = "review"
    if not budget["status"] and status != "review":
        # Existing admission totals include concurrent and ambiguous holds.
        # Never treat pre-cutover unclassified usage as confirmed consumption.
        batch.settled = _account(usage.usage.get("settled", {}), run.task_id, batch.counts)
        usage.usage = {**usage.usage, "settled": batch.settled}
    if status == "more" and any(
        batch.counts[key] and budget.get("daily", {}).get(key) == batch.counts[key] for key in SEARCH_COUNTERS
    ):
        status = "daily"
    if status == "more" and budget.get("automatic") and not batch.hard_limit:
        original = _cursor(row)
        if any(original.get(key) != batch.cursor.get(key) for key in ("from", "feeds", "discovery")):
            status = "automatic"
    row.status = status
    row.snapshot = {
        **row.snapshot,
        "counts": batch.counts,
        "pages": batch.pages,
        "hard_limit": batch.hard_limit,
        "window": (
            _plus(row.snapshot["previous"], batch.counts)
            if row.snapshot.get("previous") is not None and status != "review"
            else None
        ),
        "analyzed": batch.analyzed,
        "carry": carry,
        "confirmed": batch.cursor["from"],
        "replies_pending": any(feed.get("replies") for feed in batch.cursor["feeds"].values()),
    }
    if status == "complete":
        row.cursor_encrypted = _encode({"complete": True})
    else:
        batch.cursor["seen"] = sorted(batch.seen)
        row.cursor_encrypted = _encode(batch.cursor)
    if status in (*WAIT, "automatic", "review"):
        run.result = {**(run.result or {}), "coverage": "partial"}
        if run.trigger_id:
            from app.models.planner import TaskTrigger

            trigger = await session.scalar(
                select(TaskTrigger)
                .where(
                    TaskTrigger.id == run.trigger_id,
                    TaskTrigger.tenant_id == run.tenant_id,
                    TaskTrigger.revision == run.revision,
                )
                .with_for_update()
            )
            if trigger and (trigger.enabled or trigger.search_hold):
                trigger.search_from = datetime.fromisoformat(batch.cursor["from"])
                trigger.enabled, trigger.next_due_at = False, None
                trigger.search_hold = {"reason": "limit", "revision": run.revision, "principal": run.principal_id}


def report(row, *, viewer_id=None):
    snap = row.snapshot
    counts = snap["counts"]
    state = {
        "more": "Есть ещё публикации",
        "daily": "Дневной лимит исчерпан",
        "unknown": "Полнота не подтверждена",
        "failure": "Ошибка сбора",
        "policy": "Нет доступного лимита",
        "complete": "Период проверен",
        "review": "Требуется проверка",
        "cancelled": "Запуск отменён до начала сбора",
        "stopped": "Сбор остановлен",
        "skipped": "Остаток периода пропущен",
        "slice": "Проверяется следующий период",
        "automatic": "Автопродолжение",
        "approved": "Продолжение разрешено",
        "running": "Сбор идёт",
        "pending": "В очереди",
    }[row.status]

    def stamp(value):
        return datetime.fromisoformat(value).astimezone(timezone.utc).strftime("%d.%m.%Y %H:%M")

    start, end = stamp(snap["start"]), stamp(snap["target"])
    covered = stamp(snap.get("confirmed", snap["start"]))
    parts = [
        state,
        f"просмотрено {counts['scanned']}",
        f"сохранено {counts['saved']}",
        f"проанализировано {snap['analyzed']}",
        f"комментариев {counts['comments']}",
        f"запросов {counts['requests']}",
    ]
    if row.status == "review":
        parts = [state, "итоговые счётчики не подтверждены"]
    if covered != start or row.status == "complete":
        parts.append(f"проверено {start} – {covered} UTC")
    if row.status != "complete":
        parts.append(f"не подтверждено {covered} – {end} UTC")
    if snap.get("replies_pending"):
        parts.append("проверены не все комментарии")
    if row.parent_id:
        parts.append(f"продолжение запуска №{row.parent_id}")
    daily = (snap.get("budget") or {}).get("daily", {}).get("scanned")
    if daily is not None and viewer_id == snap["budget"].get("holder") and viewer_id is not None:
        if row.status == "review":
            parts.append(f"до запуска было доступно {daily}")
        else:
            parts.append(f"остаток на момент запуска {max(0, daily - counts['scanned'])}")
    if row.status == "daily":
        parts.append(f"сброс {stamp(snap['budget']['reset'])} UTC")
    return " · ".join(parts)


async def preview(session, task, identity):
    from app.services.planner.canonical_tasks import task_service
    from app.services.task_chat import _latest_definition
    from app.services.task_execution_plans import execution_plan_service
    from app.services.task_search_recovery import is_social_search

    stored = await execution_plan_service._revision(session, task)
    if not stored:
        return None
    try:
        plan, _ = _latest_definition(stored)
    except (ValueError, TypeError, KeyError):
        return None
    if not is_social_search(plan):
        return None
    row = await latest(session, task, stored.revision)
    try:
        budget = await allowance(session, task, stored.revision, identity[1], plan)
    except ServicePlanPolicyError:
        budget = {"limits": ZERO, "eligible": False, "status": "policy", "daily": {}}
    waiting = bool(row and row.status in (*WAIT, "automatic"))
    runner = await task_service.can_run(session, task, identity)
    owner = task.owner_user_id == identity[1]
    review = bool(row and row.status == "review")
    return dict(
        revision=stored.revision,
        owner=owner,
        can_configure=owner and runner and not task.paused_at and task.status not in ("done", "cancelled"),
        review=review,
        waiting=waiting,
        stopped=bool(row and row.status == "stopped"),
        report=report(row, viewer_id=identity[1]) if row else None,
        parent=row.run_id if row else 0,
        runner=waiting and runner and row.principal_id == identity[1] and not task.paused_at,
        can_stop=waiting and runner and not task.paused_at,
        pending_auto=waiting and row.status == "automatic",
        edit=await task_service.can_edit_queries(session, task, identity),
        options=await _options(session, task, stored.revision) if owner else {},
        analyzes=bool(_model_steps(plan)),
        limits=budget["limits"] if owner else {},
        eligible=budget["eligible"],
        remaining=budget["daily"].get("scanned") if owner else None,
        blocked=review or bool(budget["status"]) or bool(row and row.snapshot.get("hard_limit")),
        budget_status=budget["status"],
    )


async def _held_trigger(session, task, row, actor):
    from app.models.planner import TaskTrigger

    trigger = await session.scalar(
        select(TaskTrigger)
        .where(
            TaskTrigger.task_id == task.id,
            TaskTrigger.tenant_id == task.tenant_id,
            TaskTrigger.revision == row.revision,
            TaskTrigger.principal_id == actor,
            TaskTrigger.enabled.is_(False),
        )
        .with_for_update()
    )
    hold = trigger.search_hold if trigger else None
    if (
        not hold
        or hold.get("reason") != "limit"
        or hold.get("revision") != row.revision
        or hold.get("principal") != actor
    ):
        raise ValueError("search_changed")
    return trigger


async def _unsettled_run(session, task):
    return await session.scalar(
        select(TaskRun.id)
        .where(
            TaskRun.tenant_id == task.tenant_id,
            TaskRun.task_id == task.id,
            TaskRun.status.in_(("pending", "running", "unknown")),
        )
        .limit(1)
    )


def _clear_auto_block(row):
    if row.snapshot.get("auto_blocked"):
        row.snapshot = {key: value for key, value in row.snapshot.items() if key != "auto_blocked"}


async def _mark_auto_blocked(observed, reason):
    """Surface only a current scheduler refusal. A newer decision always wins."""
    from app.services.task_execution_plans import execution_plan_service

    if not observed.snapshot["scheduled"] or observed.snapshot.get("auto_blocked") == reason:
        return
    async with async_session_maker() as session, session.begin():
        task = await session.scalar(
            select(Task)
            .where(
                Task.id == observed.task_id,
                Task.tenant_id == observed.tenant_id,
                Task.paused_at.is_(None),
                Task.status.not_in(("done", "cancelled")),
            )
            .with_for_update()
        )
        if task is None:
            return
        plan = await execution_plan_service._revision(session, task)
        if not plan or plan.revision != observed.revision:
            return
        current = await latest(session, task, observed.revision, lock=True)
        if (
            not current
            or current.run_id != observed.run_id
            or current.status != observed.status
            or current.principal_id != observed.principal_id
            or not current.snapshot["budget"].get("automatic")
            or current.snapshot.get("auto_blocked") != observed.snapshot.get("auto_blocked")
            or await _unsettled_run(session, task)
        ):
            return
        try:
            await _held_trigger(session, task, current, current.principal_id)
        except ValueError:
            return
        current.snapshot = {**current.snapshot, "auto_blocked": reason}


async def action(task_id, revision, parent_id, command, options=None, *, tick_at=None):
    from app.core.permissions import get_current_user
    from app.models.planner import TaskTrigger
    from app.services.task_chat import _latest_definition
    from app.services.task_execution_plans import execution_plan_service
    from app.services.task_run_admission import authorize_task_run, task_run_service
    from app.services.task_run_triggers import _next_occurrence, schedule_cutoff
    from app.services.task_search_recovery import is_social_search
    from app.services.tenancy.limits import require_schedule_capacity

    actor = get_current_user().id
    auto = tick_at is not None
    async with async_session_maker() as session, session.begin():
        task = await authorize_task_run(session, task_id, lock=True, member_channel="web")
        stored = await execution_plan_service._revision(session, task)
        if not stored or stored.revision != revision or task.paused_at or task.status in ("cancelled", "done"):
            raise ValueError("search_unavailable")
        plan, _ = _latest_definition(stored)
        if not is_social_search(plan):
            raise ValueError("search_unavailable")
        row = await latest(session, task, revision, lock=True)
        if (row.run_id if row else 0) != parent_id:
            raise ValueError("search_changed")
        if command in ("continue", "skip") and await _unsettled_run(session, task):
            raise ValueError("search_changed")
        linked_run = None
        if row and command in ("continue", "skip"):
            from app.services.task_run_prerequisites import require_prerequisites

            linked_run = await require_prerequisites(
                session, task, scheduled=row.snapshot["scheduled"], parent_id=row.run_id
            )
        if command == "skip":
            if auto or not row or row.principal_id != actor or row.status not in (*WAIT, "automatic"):
                raise ValueError("search_changed")
            if row.snapshot["scheduled"]:
                trigger = await _held_trigger(session, task, row, actor)
                if (cutoff := schedule_cutoff(task)) and datetime.now(timezone.utc) > cutoff:
                    raise ValueError("search_changed")
                # Resume at the first unskipped instant. Even after a long pause
                # the next occurrence will collect the full intervening backlog.
                target = datetime.fromisoformat(row.snapshot["target"]).replace(microsecond=0)
                due = _next_occurrence(trigger.cron_expression, trigger.timezone_name, target)
                trigger.search_from, trigger.search_hold = target, None
                if linked_run is None:
                    await require_schedule_capacity(session, task.tenant_id)
                    trigger.enabled, trigger.next_due_at = True, due
            row.status = "skipped"
            row.cursor_encrypted = _encode({"skipped": True})
            return
        if command == "stop":
            if not row or row.status not in (*WAIT, "automatic"):
                raise ValueError("search_changed")
            row.status = "stopped"
            if row.snapshot["scheduled"]:
                trigger = await session.scalar(
                    select(TaskTrigger)
                    .where(
                        TaskTrigger.tenant_id == task.tenant_id,
                        TaskTrigger.task_id == task.id,
                        TaskTrigger.revision == revision,
                    )
                    .with_for_update()
                )
                if trigger and (trigger.search_hold or {}).get("reason") == "limit":
                    trigger.search_hold = None
            return
        try:
            budget = await allowance(session, task, revision, actor, plan)
        except ServicePlanPolicyError:
            if auto and row and row.status in ("automatic", "daily"):
                row.status = "policy"
                _clear_auto_block(row)
                return
            raise ValueError("search_blocked") from None
        if command == "options":
            from app.services.planner.canonical_tasks import task_service
            from app.services.workspace.task_hub import may_edit_plan
            from app.types import ActionType

            identity = await task_service._actor(session, ActionType.UPDATE, member_channel="web")
            if task.owner_user_id != actor or not await may_edit_plan(session, task, identity):
                raise PermissionError("search_owner_only")
            if row and row.status in ("pending", "running", "slice", "approved"):
                raise ValueError("search_busy")
            options = dict(options or {})
            automatic = options.pop("automatic", False)
            if type(automatic) is not bool or (automatic and (not budget["eligible"] or not options.get("daily"))):
                raise ValueError("search_automatic_denied")
            if any(
                key not in (*SEARCH_COUNTERS, "daily") or type(value) is not int or not 0 < value < 2**31
                for key, value in options.items()
            ):
                raise ValueError("search_invalid_limit")
            stored.search_options = {**options, "automatic": automatic, "owner": actor}
            if row and not automatic and row.status in ("automatic", "daily"):
                _clear_auto_block(row)
                if row.status == "automatic":
                    row.status = "more"
                row.snapshot = {**row.snapshot, "budget": {**row.snapshot["budget"], "automatic": False}}
            return
        if (
            command != "continue"
            or not row
            or row.principal_id != actor
            or row.snapshot.get("hard_limit")
            or (row.status not in ("automatic", "daily") if auto else row.status not in WAIT)
        ):
            raise ValueError("search_changed")
        if auto and row.status == "daily" and not row.snapshot["budget"].get("automatic"):
            raise ValueError("manual_wait")
        if budget["status"] or (auto and not budget["automatic"]):
            if auto:
                row.status = "more" if not budget["automatic"] else budget["status"]
                _clear_auto_block(row)
                return
            raise ValueError("search_blocked")
        if row.snapshot["scheduled"]:
            trigger = await _held_trigger(session, task, row, actor)
            now = tick_at or datetime.now(timezone.utc)
            cutoff = schedule_cutoff(task)
            if cutoff and now > cutoff:
                raise ValueError("schedule_expired" if auto else "search_changed")
            await require_schedule_capacity(session, task.tenant_id)
            trigger.search_hold, trigger.next_due_at, trigger.enabled = None, now, True
            row.status = "approved"
            _clear_auto_block(row)
            row.snapshot = {**row.snapshot, "auto_approval": auto}
            return
        return await task_run_service.admit_manual(
            task.id,
            expected_revision=revision,
            request_key=f"search-{parent_id}",
            parent_id=parent_id,
            automatic=auto,
            session=session,
        )


async def advance_automatic(tenant_id, now):
    from sqlalchemy import and_, func, or_
    from sqlalchemy.orm import aliased

    from app.core.access_catalog import workspace_grants
    from app.core.permissions import permission_scope
    from app.models import User
    from app.services.planner.canonical_tasks import task_service
    from app.types import ActionType

    # Old approvals and superseded revisions cannot displace live work in the bounded scan.
    sibling = aliased(TaskSearchBatch)
    latest_run = (
        select(func.max(sibling.run_id))
        .where(sibling.tenant_id == tenant_id, sibling.task_id == TaskSearchBatch.task_id)
        .correlate(TaskSearchBatch)
        .scalar_subquery()
    )
    latest_revision = (
        select(func.max(TaskPlanRevision.revision))
        .where(TaskPlanRevision.tenant_id == tenant_id, TaskPlanRevision.task_id == TaskSearchBatch.task_id)
        .correlate(TaskSearchBatch)
        .scalar_subquery()
    )
    async with async_session_maker() as session:
        queued = list(
            await session.scalars(
                select(TaskSearchBatch)
                .where(
                    TaskSearchBatch.tenant_id == tenant_id,
                    TaskSearchBatch.revision == latest_revision,
                    TaskSearchBatch.run_id == latest_run,
                    or_(
                        TaskSearchBatch.status == "automatic",
                        and_(
                            TaskSearchBatch.status == "daily",
                            TaskSearchBatch.snapshot["budget"]["automatic"].as_boolean().is_(True),
                            TaskSearchBatch.snapshot["budget"]["day"].as_string()
                            < now.astimezone(timezone.utc).date().isoformat(),
                        ),
                    ),
                )
                .order_by(TaskSearchBatch.run_id)
                .limit(50)
            )
        )
    for row in queued:
        try:
            async with async_session_maker() as session:
                user = await session.get(User, row.principal_id)
                with permission_scope(user):
                    identity = await task_service._actor(session, ActionType.VIEW, member_channel="web")
            with permission_scope(user, member_grants=workspace_grants(identity[2])):
                await action(row.task_id, row.revision, row.run_id, "continue", tick_at=now)
        except (PermissionError, LookupError):
            await _mark_auto_blocked(row, "access")
        except ValueError as error:
            # A competing admission, stale revision or manual decision is
            # not an automatic failure and must never publish a new hold.
            reason = {"workspace_task_limit": "capacity", "schedule_expired": "deadline"}.get(str(error))
            if reason:
                await _mark_auto_blocked(row, reason)
