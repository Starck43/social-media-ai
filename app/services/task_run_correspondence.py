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
    for row, verified in rows:
        if (row.connection_id, row.id) not in refs:
            continue
        if verified and row.direction == "inbound":
            key = ("contact", row.contact_id)
        elif row.sender_encrypted:
            key = ("account", row.connection_id, row.channel, row.sender_encrypted)
        else:
            key = ("message", row.id)
        groups.setdefault(key, []).append(row.id)
    references = tuple({"kind": "message_group", "message_ids": ids} for ids in groups.values())
    if len(json.dumps(references).encode()) > MAX_CHECKPOINT_BYTES:
        raise TaskRunStopped("task_checkpoint_limit")
    return StepOutput([], len(groups), references=references)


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
