"""Pin connected correspondence accounts and read their permitted saved metadata.

Live channel ingestion and sender grouping are owned by the correspondence service.
A saved-metadata read never claims a successful refresh from an external provider.
"""

import json

from sqlalchemy import Integer, any_, cast, exists, or_, select
from sqlalchemy.dialects.postgresql import ARRAY

from app.integrations.catalog import PROVIDERS
from app.integrations.task_resources import WorkspaceAccountPin
from app.models import ContactIdentity, WorkspaceConnection
from app.models.communications.message import MessageThread, UnifiedMessage
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.task_parameters import parse_step_parameters
from app.types import ActionType


async def account_scope(session, tenant_id, principal_id, step):
    providers = {provider.id for provider in PROVIDERS.values() if provider.correspondence}
    query = select(WorkspaceConnection).where(
        WorkspaceConnection.tenant_id == tenant_id,
        WorkspaceConnection.owner_user_id == principal_id,
        WorkspaceConnection.is_active.is_(True),
        or_(
            WorkspaceConnection.provider_id.in_(providers),
            exists(
                select(UnifiedMessage.id).where(
                    UnifiedMessage.tenant_id == tenant_id,
                    UnifiedMessage.connection_id == WorkspaceConnection.id,
                )
            ),
        ),
    )
    if step.account_scope == "selected":
        query = query.where(WorkspaceConnection.id.in_(step.connection_ids))
    rows = list(await session.scalars(query.order_by(WorkspaceConnection.id)))
    if step.account_scope == "selected" and {row.id for row in rows} != set(step.connection_ids):
        raise ExecutionPlanError("resource_unavailable")
    return [{"id": row.id, "pin": WorkspaceAccountPin.from_connection(row).digest} for row in rows]


async def permitted_accounts(session, snapshot, tenant_id, actor_id):
    """Keep only currently usable account identities pinned at admission."""
    pins = {
        (account["id"], account["pin"])
        for accounts in snapshot.get("correspondence_accounts", {}).values()
        for account in accounts
    }
    if not pins:
        return set()
    connections = await session.scalars(
        select(WorkspaceConnection)
        .where(
            WorkspaceConnection.tenant_id == tenant_id,
            WorkspaceConnection.owner_user_id == actor_id,
            WorkspaceConnection.is_active.is_(True),
            WorkspaceConnection.state == "verified",
            WorkspaceConnection.id == any_(cast(sorted({account_id for account_id, _ in pins}), ARRAY(Integer))),
        )
        .execution_options(populate_existing=True)
    )
    return {row.id for row in connections if (row.id, WorkspaceAccountPin.from_connection(row).digest) in pins}


def visible_messages(tenant_id, account_ids, message_ids):
    return (
        UnifiedMessage.tenant_id == tenant_id,
        UnifiedMessage.connection_id == any_(cast(sorted(account_ids), ARRAY(Integer))),
        UnifiedMessage.id == any_(cast(sorted(message_ids), ARRAY(Integer))),
        UnifiedMessage.is_hidden.is_(False),
        UnifiedMessage.unavailable_at.is_(None),
    )


async def group_connected_messages(session, context, step, inputs, resources):
    """Group admitted saved messages; receipts carry IDs only."""
    from app.core.pii import decrypt_pii
    from app.models.managers.unified_message_manager import require_message_permission
    from app.models.planner import TaskRun
    from app.services.task_run_operations import StepOutput
    from app.services.task_run_worker import MAX_CHECKPOINT_BYTES, TaskRunStopped

    require_message_permission(ActionType.VIEW)
    encrypted = await session.scalar(
        select(TaskRun.admitted_inputs_encrypted).where(
            TaskRun.id == context.run_id, TaskRun.tenant_id == context.tenant_id
        )
    )
    snapshot = json.loads(decrypt_pii(encrypted))
    allowed = await permitted_accounts(session, snapshot, context.tenant_id, context.principal_id)
    refs = {(connection, message) for upstream in inputs["messages"] for connection, message, _ in upstream}
    verified_contact = exists(
        select(ContactIdentity.id).where(
            ContactIdentity.tenant_id == context.tenant_id,
            ContactIdentity.contact_id == UnifiedMessage.contact_id,
            ContactIdentity.verified.is_(True),
        )
    )
    rows = await session.execute(
        select(UnifiedMessage, verified_contact.label("verified"))
        .where(*visible_messages(context.tenant_id, allowed, {message for _, message in refs}))
        .order_by(UnifiedMessage.id)
    )
    groups = {}
    seen_threads: set[tuple[int, int]] = set()
    for row, verified in rows:
        if (row.connection_id, row.id) not in refs:
            continue
        if row.thread_id is not None:
            seen_threads.add((int(row.connection_id), int(row.thread_id)))
        if verified and row.direction == "inbound":
            key = ("contact", row.contact_id)
        elif row.sender_encrypted:
            key = ("account", row.connection_id, row.channel, row.sender_encrypted)
        else:
            key = ("message", row.id)
        groups.setdefault(key, []).append(row.id)
    references = tuple({"kind": "message_group", "message_ids": ids} for ids in groups.values())
    thread_refs = [[cid, tid] for cid, tid in sorted(seen_threads)]
    if (
        len(json.dumps(references).encode()) > MAX_CHECKPOINT_BYTES
        or len(json.dumps(thread_refs).encode()) > MAX_CHECKPOINT_BYTES
    ):
        raise TaskRunStopped("task_checkpoint_limit")
    return StepOutput(thread_refs, len(groups), references=references)


async def visible_message_groups(session, run, identity):
    """Filter every member again before projecting links to Messages."""
    from app.core.pii import decrypt_pii
    from app.services.task_execution_plans import _permits

    if not _permits(identity, "unifiedmessage", ActionType.VIEW):
        return []
    groups = [
        ref["message_ids"]
        for refs in (run.result or {}).get("artifacts", {}).values()
        for ref in refs
        if ref["kind"] == "message_group"
    ]
    if not groups:
        return []
    snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
    allowed = await permitted_accounts(session, snapshot, identity[0], identity[1])
    rows = await session.execute(
        select(UnifiedMessage.id, MessageThread.id, UnifiedMessage.sent_at)
        .outerjoin(
            MessageThread,
            (MessageThread.tenant_id == UnifiedMessage.tenant_id)
            & (MessageThread.connection_id == UnifiedMessage.connection_id)
            & (MessageThread.id == UnifiedMessage.thread_id),
        )
        .where(*visible_messages(identity[0], allowed, {message for group in groups for message in group}))
    )
    links = {
        message: (
            sent_at,
            {"id": message, **({"url": f"/communications?thread_id={thread}"} if thread is not None else {})},
        )
        for message, thread, sent_at in rows
    }
    # Chronological order is owned here as well as by the sink: the saved-metadata
    # path groups by insertion order, so every projected group is ordered by
    # ``sent_at`` with the message ID as the stable tiebreak.
    return [
        {
            "kind": "message_group",
            "messages": [item for _, item in sorted(visible, key=lambda pair: (pair[0], pair[1]["id"]))],
        }
        for group in groups
        if (visible := [links[message] for message in group if message in links])
    ]


async def read_connected(session, context, step, inputs, resources):
    from app.core.pii import decrypt_pii
    from app.models.managers.unified_message_manager import require_message_permission
    from app.models.planner import TaskRun
    from app.services.task_run_operations import StepOutput, date_window
    from app.services.task_run_worker import MAX_CHECKPOINT_BYTES, TaskRunStopped

    require_message_permission(ActionType.VIEW)
    run = await session.scalar(
        select(TaskRun).where(
            TaskRun.id == context.run_id,
            TaskRun.tenant_id == context.tenant_id,
        )
    )
    snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
    accounts = snapshot.get("correspondence_accounts", {}).get(step.name)
    if accounts is None:
        raise TaskRunStopped("correspondence_scope_unavailable")
    output = []
    coverage = []
    parameters = parse_step_parameters(step.operation, step.parameters) if step.parameters is not None else step
    for saved in accounts:
        connection = await session.scalar(
            select(WorkspaceConnection)
            .where(
                WorkspaceConnection.id == saved["id"],
                WorkspaceConnection.tenant_id == context.tenant_id,
                WorkspaceConnection.owner_user_id == context.principal_id,
                WorkspaceConnection.is_active.is_(True),
            )
            .execution_options(populate_existing=True)
        )
        if (
            connection is None
            or connection.state != "verified"
            or WorkspaceAccountPin.from_connection(connection).digest != saved["pin"]
        ):
            coverage.append({"connection_id": saved["id"], "count": 0, "status": "unavailable"})
            continue
        query = select(UnifiedMessage).where(
            UnifiedMessage.tenant_id == context.tenant_id,
            UnifiedMessage.connection_id == connection.id,
            UnifiedMessage.is_hidden.is_(False),
            UnifiedMessage.unavailable_at.is_(None),
            UnifiedMessage.sent_at <= context.effective_at,
        )
        if parameters.window is not None:
            from datetime import datetime, time, timedelta, timezone

            start, end = date_window(parameters.window, context.effective_at)
            query = query.where(
                UnifiedMessage.sent_at >= datetime.combine(start, time.min, tzinfo=timezone.utc),
                UnifiedMessage.sent_at < datetime.combine(end + timedelta(days=1), time.min, tzinfo=timezone.utc),
            )
        # Read all pages in the admitted window. The worker checkpoint size is
        # an explicit bounded failure, never a silently truncated source list.
        last_id = 0
        count = 0
        while True:
            rows = list(
                await session.scalars(
                    query.where(UnifiedMessage.id > last_id)
                    .order_by(UnifiedMessage.id)
                    .limit(parameters.max_items or 100)
                )
            )
            if not rows:
                break
            output.extend([[row.connection_id, row.id, row.thread_id] for row in rows])
            if len(json.dumps(output).encode()) > MAX_CHECKPOINT_BYTES:
                raise TaskRunStopped("task_checkpoint_limit")
            count += len(rows)
            last_id = rows[-1].id
        coverage.append(
            {
                "connection_id": connection.id,
                "count": count,
                "status": "stored_metadata",
                "refresh": "reader_required",
            }
        )
    return StepOutput(output, len(output), coverage=tuple(coverage))


MAX_TRIAGE_THREADS = 200


def build_scenario_triage_callable(scenario, *, context):
    """Seam for optional scenario-backed triage classification.

    Per owner decision (2026-12-12, docs/tasks/p22-t25.md), in P22-T25 the pinned
    scenario is the explicit opt-in and version pin for ``messages.triage`` while
    classification remains on the accepted P20-T09 deterministic metadata-first
    baseline (zero paid LLM calls). Batched scenario-driven classification with a
    hard batch/cost cap is deferred to P22-T69.
    """
    _ = (scenario, context)
    return None


async def triage_messages(session, context, step, inputs, resources):
    """Classify authorized persisted threads produced upstream using the pinned scenario (P22-T25).

    Consumes ONLY thread references emitted on the ``threads`` input port, re-checks
    live account/thread authorization against the admitted snapshot, never re-ingests,
    never queries unscoped threads, and never stores or indexes message bodies (D3/D11).
    """
    from app.core.permissions import get_current_user, has_permission
    from app.core.pii import decrypt_pii
    from app.models import Contact
    from app.models.managers.unified_message_manager import require_message_permission
    from app.models.planner import TaskRun
    from app.services.communications.triage import (
        TRIAGE_CATEGORIES,
        _is_connection_revoked,
        get_user_triage_override,
        triage_thread_record,
    )
    from app.services.task_run_operations import StepOutput
    from app.services.task_run_social import pinned_scenario
    from app.services.task_run_worker import MAX_CHECKPOINT_BYTES, TaskRunStopped, TaskStepUnavailable

    require_message_permission(ActionType.VIEW)
    scenario = pinned_scenario(context, step)
    parameters = parse_step_parameters(step.operation, step.parameters)
    max_items = min(parameters.max_items or MAX_TRIAGE_THREADS, MAX_TRIAGE_THREADS)

    encrypted = await session.scalar(
        select(TaskRun.admitted_inputs_encrypted).where(
            TaskRun.id == context.run_id,
            TaskRun.tenant_id == context.tenant_id,
        )
    )
    snapshot = json.loads(decrypt_pii(encrypted))
    admitted_ids = sorted(
        {
            int(account["id"])
            for accounts in snapshot.get("correspondence_accounts", {}).values()
            for account in accounts
            if isinstance(account, dict) and isinstance(account.get("id"), int)
        }
    )
    allowed = await permitted_accounts(session, snapshot, context.tenant_id, context.principal_id)

    coverage_by_conn: dict[int, dict] = {}
    for cid in admitted_ids:
        coverage_by_conn[cid] = {
            "connection_id": cid,
            "status": "triaged" if cid in allowed else "unavailable",
            "count": 0,
            "counts_by_category": {cat: 0 for cat in TRIAGE_CATEGORIES},
        }
    if admitted_ids and not allowed:
        raise TaskStepUnavailable("resource_unavailable", coverage=tuple(coverage_by_conn.values()))

    # Collect ONLY persisted (connection_id, thread_id) references emitted upstream.
    candidate_refs: list[tuple[int, int]] = []
    seen_pairs: set[tuple[int, int]] = set()
    for upstream in inputs["threads"]:
        for pair in upstream:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            cid, tid = pair[0], pair[1]
            if type(cid) is not int or type(tid) is not int or cid <= 0 or tid <= 0:
                continue
            key = (cid, tid)
            if key not in seen_pairs:
                seen_pairs.add(key)
                candidate_refs.append(key)

    allowed_refs = [(cid, tid) for cid, tid in candidate_refs if cid in allowed][:max_items]
    counts_by_category = {cat: 0 for cat in TRIAGE_CATEGORIES}
    output_rows: list[list[str]] = []
    thread_artifacts: list[dict] = []

    if allowed_refs:
        conn_ids = sorted({cid for cid, _ in allowed_refs})
        thread_ids = sorted({tid for _, tid in allowed_refs})
        conn_rows = {
            row.id: row
            for row in (
                await session.scalars(
                    select(WorkspaceConnection)
                    .where(
                        WorkspaceConnection.tenant_id == context.tenant_id,
                        WorkspaceConnection.owner_user_id == context.principal_id,
                        WorkspaceConnection.id == any_(cast(conn_ids, ARRAY(Integer))),
                    )
                    .execution_options(populate_existing=True)
                )
            ).all()
        }
        thread_rows = {
            (row.connection_id, row.id): row
            for row in (
                await session.scalars(
                    select(MessageThread)
                    .where(
                        MessageThread.tenant_id == context.tenant_id,
                        MessageThread.connection_id == any_(cast(conn_ids, ARRAY(Integer))),
                        MessageThread.id == any_(cast(thread_ids, ARRAY(Integer))),
                    )
                    .execution_options(populate_existing=True)
                )
            ).all()
        }
        msg_rows = list(
            (
                await session.scalars(
                    select(UnifiedMessage)
                    .where(
                        UnifiedMessage.tenant_id == context.tenant_id,
                        UnifiedMessage.connection_id == any_(cast(conn_ids, ARRAY(Integer))),
                        UnifiedMessage.thread_id == any_(cast(thread_ids, ARRAY(Integer))),
                        UnifiedMessage.is_hidden.is_(False),
                        UnifiedMessage.unavailable_at.is_(None),
                    )
                    .order_by(UnifiedMessage.sent_at.asc(), UnifiedMessage.id.asc())
                )
            ).all()
        )
        msgs_by_thread: dict[tuple[int, int], list] = {}
        for msg in msg_rows:
            if msg.connection_id is not None and msg.thread_id is not None:
                msgs_by_thread.setdefault((int(msg.connection_id), int(msg.thread_id)), []).append(msg)

        cur_user = get_current_user()
        can_view_contact = bool(cur_user is not None and has_permission(cur_user, "contact", ActionType.VIEW))
        contacts_by_id: dict[int, str | None] = {}
        if can_view_contact:
            contact_ids = sorted(
                {
                    int(th.contact_id)
                    for th in thread_rows.values()
                    if isinstance(th.contact_id, int) and th.contact_id > 0
                }
            )
            if contact_ids:
                for contact in (
                    await session.scalars(
                        select(Contact).where(
                            Contact.tenant_id == context.tenant_id,
                            Contact.id == any_(cast(contact_ids, ARRAY(Integer))),
                        )
                    )
                ).all():
                    contacts_by_id[int(contact.id)] = contact.display_name_encrypted

        allow_paid = (
            bool(parameters.allow_paid_model)
            and not bool(context.plan.dry_run)
            and bool(context.plan.pay_with_own_account)
        )
        model_callable = build_scenario_triage_callable(scenario, context=context)

        for cid, tid in allowed_refs:
            thread = thread_rows.get((cid, tid))
            conn = conn_rows.get(cid)
            if thread is None or conn is None or _is_connection_revoked(conn, thread):
                continue
            override = await get_user_triage_override(
                session,
                context.tenant_id,
                tid,
                user_id=context.principal_id,
            )
            contact_name = (
                contacts_by_id.get(int(thread.contact_id))
                if (can_view_contact and isinstance(thread.contact_id, int) and thread.contact_id > 0)
                else None
            )
            triage_res = triage_thread_record(
                thread,
                tenant_id=context.tenant_id,
                user_id=context.principal_id,
                messages=msgs_by_thread.get((cid, tid), ()),
                contact_display_name=contact_name,
                connection=conn,
                can_view_contact=can_view_contact,
                transient_preview=None,
                allow_transient_preview=False,
                model_callable=model_callable,
                allow_paid_model=allow_paid,
                override=override,
            )
            thread_ref = f"communication_thread:{triage_res.thread_id}"
            bounded_reason = str(triage_res.reason or "")[:240]
            output_rows.append([thread_ref, triage_res.category, bounded_reason])
            counts_by_category[triage_res.category] = counts_by_category.get(triage_res.category, 0) + 1
            cov = coverage_by_conn.setdefault(
                cid,
                {
                    "connection_id": cid,
                    "status": "triaged",
                    "count": 0,
                    "counts_by_category": {cat: 0 for cat in TRIAGE_CATEGORIES},
                },
            )
            cov["count"] += 1
            cov["counts_by_category"][triage_res.category] = cov["counts_by_category"].get(triage_res.category, 0) + 1
            thread_artifacts.append(
                {
                    "kind": "triage_thread",
                    "thread_id": triage_res.thread_id,
                    "thread_ref": thread_ref,
                    "connection_id": cid,
                    "channel": triage_res.channel,
                    "category": triage_res.category,
                    "category_label": triage_res.category_label,
                    "reason": bounded_reason,
                    "recommended_priority": triage_res.recommended_priority,
                    "basis": triage_res.basis,
                    "model_status": triage_res.model_status,
                    "proposal_id": f"proposal:planner_task:{triage_res.thread_id}",
                    "can_create_task": True,
                    "scenario_id": scenario.id,
                    "persisted_body_cache": False,
                    "indexed_body": False,
                    "url": f"/communications?thread_id={triage_res.thread_id}",
                }
            )

    summary_artifact = {
        "kind": "triage_summary",
        "scenario_id": scenario.id,
        "scenario_name": str(scenario.name or "")[:120],
        "total": len(output_rows),
        "counts_by_category": counts_by_category,
        "persisted_body_cache": False,
        "indexed_body": False,
    }
    references = (summary_artifact, *thread_artifacts)
    if (
        len(json.dumps(output_rows, ensure_ascii=False).encode()) > MAX_CHECKPOINT_BYTES
        or len(json.dumps(references, ensure_ascii=False).encode()) > MAX_CHECKPOINT_BYTES
    ):
        raise TaskRunStopped("task_checkpoint_limit")
    return StepOutput(
        output_rows,
        len(output_rows),
        references=references,
        coverage=tuple(coverage_by_conn.values()),
    )


async def visible_triage_results(session, run, identity):
    """Filter stored triage artifacts against the viewer's live account permissions (P22-T25)."""
    from app.core.pii import decrypt_pii
    from app.services.communications.triage import TRIAGE_CATEGORIES
    from app.services.task_execution_plans import _permits

    empty_counts = {cat: 0 for cat in TRIAGE_CATEGORIES}
    if not _permits(identity, "unifiedmessage", ActionType.VIEW):
        return {
            "counts_by_category": empty_counts,
            "items": [],
            "scenario_id": None,
            "persisted_body_cache": False,
            "indexed_body": False,
        }
    snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
    allowed = await permitted_accounts(session, snapshot, identity[0], identity[1])
    scenario_id = None
    items = []
    counts = dict(empty_counts)
    for refs in (run.result or {}).get("artifacts", {}).values():
        if not isinstance(refs, list):
            continue
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            kind = ref.get("kind")
            if kind == "triage_summary" and scenario_id is None:
                scenario_id = ref.get("scenario_id")
            elif kind == "triage_thread" and ref.get("connection_id") in allowed:
                cat = ref.get("category")
                if cat in counts:
                    counts[cat] += 1
                items.append(dict(ref))
    return {
        "counts_by_category": counts,
        "items": items,
        "scenario_id": scenario_id,
        "persisted_body_cache": False,
        "indexed_body": False,
    }
