"""Pin connected correspondence accounts and read their permitted saved metadata.

A saved-metadata read never claims a successful refresh. An intake reader
requires a verified account, an explicit selection and a pinned grant.
"""

import json
from datetime import datetime, time, timezone
from types import SimpleNamespace

from sqlalchemy import Integer, any_, cast, exists, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import load_only

from app.integrations.catalog import PROVIDERS
from app.integrations.task_resources import WorkspaceAccountPin
from app.models import ContactIdentity, WorkspaceConnection
from app.models.communications.message import MessageThread, UnifiedMessage
from app.services.communications.history_intake import (
    JOURNAL_LIMIT,
    HistoryUnavailable,
    bot_membership,
    history_binding,
    refresh_history,
)
from app.services.communications.vk_history import (
    MAX_VK_HISTORY_ITEMS,
    VKHistoryUnavailable,
    current_vk_history_reader,
    vk_history_grant,
    vk_history_row_scope,
)
from app.services.connections.visibility import hidden_providers
from app.services.contacts.audience import workspace_contact_predicate
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.task_parameters import parse_step_parameters
from app.services.task_source_eligibility import eligible_connection
from app.types import ActionType


async def account_scope(session, tenant_id, principal_id, step, *, direct_mail_only=False):
    """Admit the whole selected direct-mail set for the opt-in contact sink.

    Other correspondence readers retain their existing selection semantics.
    A valid Telegram history pin is not an IMAP profile-sharing grant.
    """
    if direct_mail_only and step.account_scope != "selected":
        raise ExecutionPlanError("sink_unavailable")
    hidden = await hidden_providers(session, principal_id)
    providers = {provider.id for provider in PROVIDERS.values() if provider.correspondence}
    query = select(WorkspaceConnection).where(
        *eligible_connection(tenant_id, principal_id),
        WorkspaceConnection.provider_id.not_in(hidden),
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
        if len(step.connection_ids) > 100:
            raise ExecutionPlanError("invalid_account_scope")
        query = query.where(WorkspaceConnection.id.in_(step.connection_ids))
    rows = await session.scalars(query.order_by(WorkspaceConnection.id).execution_options(populate_existing=True))
    accounts = []
    for row in rows:
        try:
            binding = history_binding(row)
        except HistoryUnavailable:
            continue
        if direct_mail_only and (
            binding is None or binding.chat_id is not None or not binding.folders or vk_history_grant(row)
        ):
            raise ExecutionPlanError("sink_unavailable")
        if binding and step.account_scope != "selected":
            # Never auto-enrol a consent-scoped journal in a legacy all-connected task.
            continue
        accounts.append(
            {
                "id": row.id,
                "pin": WorkspaceAccountPin.from_connection(row).digest,
                **({"vk_history_grant": grant} if (grant := vk_history_grant(row)) else {}),
                **({"history_pin": binding.digest} if binding else {}),
            }
        )
    if step.account_scope == "selected" and {item["id"] for item in accounts} != set(step.connection_ids):
        raise ExecutionPlanError("sink_unavailable" if direct_mail_only else "resource_unavailable")
    return accounts


async def permitted_accounts(session, snapshot, tenant_id, actor_id):
    """Keep only currently usable account identities pinned at admission."""
    pins = {
        (account["id"], account["pin"], account.get("vk_history_grant"), account.get("history_pin"))
        for accounts in snapshot.get("correspondence_accounts", {}).values()
        for account in accounts
    }
    if not pins:
        return set()
    hidden = await hidden_providers(session, actor_id)
    connections = await session.scalars(
        select(WorkspaceConnection)
        .where(
            *eligible_connection(tenant_id, actor_id),
            WorkspaceConnection.provider_id.not_in(hidden),
            WorkspaceConnection.id == any_(cast(sorted({pin[0] for pin in pins}), ARRAY(Integer))),
        )
        .execution_options(populate_existing=True)
    )
    allowed = set()
    for row in connections:
        try:
            binding = history_binding(row)
        except HistoryUnavailable:
            continue
        if (
            row.id,
            WorkspaceAccountPin.from_connection(row).digest,
            vk_history_grant(row),
            binding.digest if binding else None,
        ) in pins:
            allowed.add(row.id)
    return allowed


def _visible_vk_messages(actor_id):
    return or_(
        UnifiedMessage.channel != "vk",
        exists(
            select(WorkspaceConnection.id).where(
                WorkspaceConnection.tenant_id == UnifiedMessage.tenant_id,
                WorkspaceConnection.id == UnifiedMessage.connection_id,
                WorkspaceConnection.owner_user_id == actor_id,
                WorkspaceConnection.is_active.is_(True),
                WorkspaceConnection.state == "verified",
                *vk_history_row_scope(UnifiedMessage.original_id, "vk:"),
            )
        ),
    )


def visible_messages(tenant_id, actor_id, account_ids, message_ids):
    return (
        UnifiedMessage.tenant_id == tenant_id,
        UnifiedMessage.connection_id == any_(cast(sorted(account_ids), ARRAY(Integer))),
        UnifiedMessage.id == any_(cast(sorted(message_ids), ARRAY(Integer))),
        UnifiedMessage.is_hidden.is_(False),
        UnifiedMessage.unavailable_at.is_(None),
        _visible_vk_messages(actor_id),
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
            ContactIdentity.connection_id == UnifiedMessage.connection_id,
            ContactIdentity.verified.is_(True),
        )
    )
    rows = await session.execute(
        select(UnifiedMessage, verified_contact.label("verified"))
        .where(*visible_messages(context.tenant_id, context.principal_id, allowed, {message for _, message in refs}))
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
        .where(*visible_messages(identity[0], identity[1], allowed, {message for group in groups for message in group}))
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
    from app.services.communications.ingest import ingest_vk_history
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
    start_at = None
    end_at = context.effective_at
    if parameters.window is not None:
        start, end = date_window(parameters.window, context.effective_at)
        start_at = datetime.combine(start, time.min, tzinfo=timezone.utc)
        end_at = min(end_at, datetime.combine(end, time.max, tzinfo=timezone.utc))
    hidden = await hidden_providers(session, context.principal_id)
    for saved in accounts:
        lookup = select(WorkspaceConnection).where(
            WorkspaceConnection.id == saved["id"],
            *eligible_connection(context.tenant_id, context.principal_id),
            WorkspaceConnection.provider_id.not_in(hidden),
        )
        if saved.get("history_pin"):
            lookup = lookup.with_for_update()
        connection = await session.scalar(lookup.execution_options(populate_existing=True))
        if (
            connection is None
            or connection.state != "verified"
            or WorkspaceAccountPin.from_connection(connection).digest != saved["pin"]
        ):
            coverage.append({"connection_id": saved["id"], "count": 0, "status": "unavailable"})
            continue
        refresh = "reader_required"
        member_ids = []
        try:
            binding = history_binding(connection)
            if (binding.digest if binding else None) != saved.get("history_pin"):
                raise HistoryUnavailable()
            if binding:
                if step.account_scope != "selected" or connection.id not in step.connection_ids:
                    raise HistoryUnavailable()
                if not context.plan.dry_run:
                    refresh = await refresh_history(session, connection, binding, end=end_at)
                if binding.chat_id is not None:
                    member_ids, truncated = bot_membership(connection, binding)
                    if truncated:
                        refresh = "partial"
        except (PermissionError, OSError):
            coverage.append({"connection_id": saved["id"], "count": 0, "status": "unavailable"})
            continue
        if connection.provider_id == "vk":
            grant = vk_history_grant(connection)
            if grant != saved.get("vk_history_grant"):
                coverage.append({"connection_id": connection.id, "count": 0, "status": "unavailable"})
                continue
            reader = current_vk_history_reader()
            if grant and "credential_id" in connection.config["vk_history"]:
                from functools import partial

                from app.services.communications.vk_personal import read_personal

                reader = partial(read_personal, session)
            if grant and reader is not None and (start_at is None or start_at <= end_at):
                try:
                    rows = await reader(
                        tenant_id=context.tenant_id,
                        actor_id=context.principal_id,
                        connection_id=connection.id,
                        grant_id=grant,
                        start=start_at,
                        end=end_at,
                        limit=MAX_VK_HISTORY_ITEMS,
                    )
                    await ingest_vk_history(
                        session,
                        connection_id=connection.id,
                        actor_id=context.principal_id,
                        account_pin=saved["pin"],
                        grant_id=grant,
                        rows=rows,
                        start=start_at,
                        end=end_at,
                    )
                except VKHistoryUnavailable:
                    coverage.append({"connection_id": connection.id, "count": 0, "status": "unavailable"})
                    continue
                refresh = "refreshed"
        query = (
            select(UnifiedMessage)
            .options(load_only(UnifiedMessage.id, UnifiedMessage.connection_id, UnifiedMessage.thread_id))
            .where(
                UnifiedMessage.tenant_id == context.tenant_id,
                UnifiedMessage.connection_id == connection.id,
                UnifiedMessage.is_hidden.is_(False),
                UnifiedMessage.unavailable_at.is_(None),
                UnifiedMessage.sent_at <= end_at,
                _visible_vk_messages(context.principal_id),
            )
        )
        if binding and binding.chat_id is not None:
            query = query.where(
                UnifiedMessage.channel == "telegram",
                UnifiedMessage.original_id.startswith(f"{binding.chat_id}:"),
                UnifiedMessage.id == any_(cast(member_ids, ARRAY(Integer))),
            )
        elif binding:
            query = query.where(
                UnifiedMessage.channel == "email",
                or_(
                    *(
                        UnifiedMessage.original_id.startswith(folder + ":", autoescape=True)
                        for folder in binding.folders
                    )
                ),
            )
        if connection.provider_id == "vk":
            query = query.where(UnifiedMessage.channel == "vk")
        if start_at is not None:
            query = query.where(UnifiedMessage.sent_at >= start_at)
        # A journal is a bounded latest-metadata view, independent of its persistent fetch cursor.
        # Legacy metadata reads retain their original all-pages contract.
        if binding:
            limit = parameters.max_items or JOURNAL_LIMIT
            latest = list(
                await session.scalars(
                    query.order_by(UnifiedMessage.sent_at.desc(), UnifiedMessage.id.desc()).limit(limit + 1)
                )
            )
            if len(latest) > limit:
                refresh = "partial"
            count = min(limit, len(latest))
            output.extend([[row.connection_id, row.id, row.thread_id] for row in reversed(latest[:limit])])
            if len(json.dumps(output).encode()) > MAX_CHECKPOINT_BYTES:
                raise TaskRunStopped("task_checkpoint_limit")
        else:
            count = 0
            last_id = 0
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
                "refresh": "reader_required" if refresh == "partial" else refresh,
                **({"history_progress": "partial"} if refresh == "partial" else {}),
            }
        )
    return StepOutput(output, len(output), coverage=tuple(coverage))


MAX_TRIAGE_THREADS = 200


def build_scenario_triage_callable(
    scenario,
    *,
    context,
    outcome: dict | None = None,
    error: Exception | None = None,
    enabled: bool = False,
):
    """Build a sync ``triage_thread_record`` model_callable bound to one batched scenario result (P22-T69).

    Returns ``None`` when paid batched classification is not enabled for the run,
    preserving the zero-spend ``baseline_only`` path of P22-T25.
    """
    _ = context
    if not enabled and outcome is None and error is None:
        return None
    scenario_id = getattr(scenario, "id", None)

    def _call(_model_input: dict) -> dict:
        if error is not None:
            raise error
        if not isinstance(outcome, dict):
            raise RuntimeError(f"scenario_model_unavailable:{scenario_id}")
        return dict(outcome)

    return _call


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
        # A thread can contain messages not attested by intake (including native
        # updates from the same chat). A triage step must not expand the saved
        # group IDs back into all messages of that thread.
        scoped = {
            account["id"]
            for accounts in snapshot.get("correspondence_accounts", {}).values()
            for account in accounts
            if account.get("history_pin") and account["id"] in conn_ids
        }
        projection = []
        if scoped:
            result = await session.scalar(
                select(TaskRun.result).where(TaskRun.id == context.run_id, TaskRun.tenant_id == context.tenant_id)
            )
            artifacts = (result or {}).get("artifacts", {})
            group_ids = sorted(
                {
                    mid
                    for name in step.inputs.get("threads", ())
                    for group in artifacts.get(name, ())
                    if group.get("kind") == "message_group"
                    for mid in group.get("message_ids", ())
                }
            )
            projection.append(
                or_(
                    UnifiedMessage.connection_id.not_in(scoped),
                    UnifiedMessage.id == any_(cast(group_ids, ARRAY(Integer))),
                )
            )
        msg_rows = list(
            (
                await session.scalars(
                    select(UnifiedMessage)
                    .where(
                        *projection,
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
        contacts_by_id: dict[int, object] = {}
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
                            workspace_contact_predicate(),
                        )
                    )
                ).all():
                    contacts_by_id[int(contact.id)] = contact

        from app.services.billing.errors import is_personal_billing_block
        from app.services.communications.triage_scenario_adapter import (
            invoke_batched_scenario_triage,
            plan_triage_batches,
            resolve_scenario_preferred_model,
        )

        # Phase 1: deterministic pre-screen for every authorized non-revoked thread.
        # Ineligible threads (user override, prompt-injection, local_only) never enter
        # a paid LLM batch and never consume the paid call/thread cap.
        prepared: list[dict] = []
        eligible_entries: list[dict] = []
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
                getattr(contacts_by_id.get(int(thread.contact_id)), "display_name_encrypted", None)
                if (can_view_contact and isinstance(thread.contact_id, int) and thread.contact_id > 0)
                else None
            )
            thread_messages = msgs_by_thread.get((cid, tid), ())
            if cid in scoped:
                if not thread_messages:
                    continue
                # Do not use global thread counts, latest activity or subject
                # from an unrelated native message in a scoped history brief.
                thread = SimpleNamespace(
                    tenant_id=context.tenant_id,
                    connection_id=cid,
                    id=tid,
                    channel=thread.channel,
                    contact_id=thread_messages[-1].contact_id,
                    message_count=len(thread_messages),
                    unread_count=sum(m.direction == "inbound" and not m.is_read for m in thread_messages),
                    last_message_at=thread_messages[-1].sent_at,
                    subject_encrypted=thread_messages[-1].subject_encrypted,
                    data_boundary=getattr(thread, "data_boundary", None),
                    unavailable_at=getattr(thread, "unavailable_at", None),
                )
                contact_name = None
            baseline_res = triage_thread_record(
                thread,
                tenant_id=context.tenant_id,
                user_id=context.principal_id,
                messages=thread_messages,
                contact_display_name=contact_name,
                standing=getattr(contacts_by_id.get(thread.contact_id), "standing", "normal"),
                connection=conn,
                can_view_contact=can_view_contact,
                transient_preview=None,
                allow_transient_preview=False,
                model_callable=None,
                allow_paid_model=False,
                override=override,
            )
            entry = {
                "cid": cid,
                "tid": tid,
                "thread": thread,
                "conn": conn,
                "override": override,
                "contact_name": contact_name,
                "messages": thread_messages,
                "baseline": baseline_res,
            }
            prepared.append(entry)
            if (
                override is None
                and not baseline_res.prompt_injection_detected
                and baseline_res.data_boundary != "local_only"
            ):
                eligible_entries.append(entry)

        # Phase 2: plan bounded batches and execute at most approved_call_cap calls.
        preferred_model = None
        context_window_tokens = None
        if parameters.paid_classification_enabled() and eligible_entries:
            preferred_model = await resolve_scenario_preferred_model(scenario)
            context_window_tokens = getattr(preferred_model, "context_window_tokens", None)

        batch_plan = plan_triage_batches(
            len(eligible_entries),
            allow_paid_model=bool(parameters.allow_paid_model),
            pay_with_own_account=bool(context.plan.pay_with_own_account),
            dry_run=bool(context.plan.dry_run),
            batch_size=int(parameters.batch_size),
            max_paid_calls=int(parameters.max_paid_calls),
            max_paid_threads=parameters.max_paid_threads,
            context_window_tokens=context_window_tokens,
        )

        batched_outcomes: dict[int, dict] = {}
        batched_errors: dict[int, Exception] = {}
        budget_denied_tids: set[int] = set()
        actual_calls = 0

        if batch_plan.approved_call_cap > 0:
            for extra in eligible_entries[batch_plan.planned_threads :]:
                budget_denied_tids.add(int(extra["tid"]))

        if batch_plan.will_spend and batch_plan.planned_threads > 0:
            capped_entries = eligible_entries[: batch_plan.planned_threads]
            step_size = batch_plan.effective_batch_size
            billing_blocked = False
            for start_idx in range(0, len(capped_entries), step_size):
                chunk = capped_entries[start_idx : start_idx + step_size]
                if billing_blocked or actual_calls >= batch_plan.approved_call_cap:
                    for item in chunk:
                        budget_denied_tids.add(int(item["tid"]))
                    continue
                payloads = [
                    {
                        "thread_id": item["baseline"].thread_id,
                        "channel": item["baseline"].channel,
                        "subject": item["baseline"].subject,
                        "sender_label": item["baseline"].contact_display_name,
                        "unread_count": item["baseline"].unread_count,
                        "message_count": item["baseline"].message_count,
                        "last_direction": item["baseline"].last_direction,
                        "baseline_category": item["baseline"].category,
                    }
                    for item in chunk
                ]
                actual_calls += 1
                try:
                    batch_map = await invoke_batched_scenario_triage(
                        scenario,
                        payloads,
                        context=context,
                        preferred_model=preferred_model,
                    )
                    for item in chunk:
                        tid_i = int(item["tid"])
                        val = batch_map.get(tid_i)
                        if isinstance(val, dict):
                            batched_outcomes[tid_i] = val
                        elif isinstance(val, Exception):
                            batched_errors[tid_i] = val
                        else:
                            batched_errors[tid_i] = ValueError(f"triage_batch_missing_thread:{tid_i}")
                except Exception as exc:  # noqa: BLE001 — accepted triage_thread_record fallback handles errors
                    if is_personal_billing_block(exc):
                        billing_blocked = True
                        for item in chunk:
                            budget_denied_tids.add(int(item["tid"]))
                    else:
                        for item in chunk:
                            batched_errors[int(item["tid"])] = exc

        # Phase 3: emit final per-thread results through accepted triage_thread_record guards.
        paid_mode_active = bool(batch_plan.approved_call_cap > 0 and not context.plan.dry_run)
        allow_paid_flag = bool(paid_mode_active and context.plan.pay_with_own_account)

        for entry in prepared:
            cid = entry["cid"]
            tid = int(entry["tid"])
            model_callable = build_scenario_triage_callable(
                scenario,
                context=context,
                outcome=batched_outcomes.get(tid),
                error=batched_errors.get(tid),
                enabled=paid_mode_active,
            )
            triage_res = triage_thread_record(
                entry["thread"],
                tenant_id=context.tenant_id,
                user_id=context.principal_id,
                messages=entry["messages"],
                contact_display_name=entry["contact_name"],
                standing=getattr(contacts_by_id.get(entry["thread"].contact_id), "standing", "normal"),
                connection=entry["conn"],
                can_view_contact=can_view_contact,
                transient_preview=None,
                allow_transient_preview=False,
                model_callable=model_callable,
                allow_paid_model=allow_paid_flag,
                budget_allowed=tid not in budget_denied_tids,
                override=entry["override"],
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
    else:
        from app.services.communications.triage_scenario_adapter import plan_triage_batches

        batch_plan = plan_triage_batches(
            0,
            allow_paid_model=bool(parameters.allow_paid_model),
            pay_with_own_account=bool(context.plan.pay_with_own_account),
            dry_run=bool(context.plan.dry_run),
            batch_size=int(parameters.batch_size),
            max_paid_calls=int(parameters.max_paid_calls),
            max_paid_threads=parameters.max_paid_threads,
        )
        actual_calls = 0

    summary_artifact = {
        "kind": "triage_summary",
        "scenario_id": scenario.id,
        "scenario_name": str(scenario.name or "")[:120],
        "total": len(output_rows),
        "counts_by_category": counts_by_category,
        "batch_size": batch_plan.effective_batch_size,
        "max_paid_calls": batch_plan.approved_call_cap,
        "planned_threads": batch_plan.planned_threads,
        "planned_calls": batch_plan.planned_calls,
        "actual_calls": actual_calls,
        "dry_run": bool(context.plan.dry_run),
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
    summary_meta: dict = {}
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
                summary_meta = {
                    "batch_size": ref.get("batch_size"),
                    "max_paid_calls": ref.get("max_paid_calls", 0),
                    "planned_threads": ref.get("planned_threads", 0),
                    "planned_calls": ref.get("planned_calls", 0),
                    "actual_calls": ref.get("actual_calls", 0),
                    "dry_run": bool(ref.get("dry_run", False)),
                }
            elif kind == "triage_thread" and ref.get("connection_id") in allowed:
                cat = ref.get("category")
                if cat in counts:
                    counts[cat] += 1
                items.append(dict(ref))
    return {
        "counts_by_category": counts,
        "items": items,
        "scenario_id": scenario_id,
        **summary_meta,
        "persisted_body_cache": False,
        "indexed_body": False,
    }
