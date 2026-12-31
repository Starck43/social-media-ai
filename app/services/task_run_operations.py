"""Bounded, read-only operations supported by the canonical worker."""

import asyncio
import hashlib
import hmac
import imaplib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.utils import getaddresses, parsedate_to_datetime
from types import MappingProxyType

from sqlalchemy import select

from app.core.config import settings
from app.integrations.email.imap_sync import (
    ImapSyncError,
    _close_imap_client,
    _decode_mime_header,
    _open_pinned_imap_client,
    get_imap_folders,
    header_access_token,
    infer_direction,
    supports_header_read,
    validate_folder_list,
)
from app.integrations.task_resources import WorkspaceAccountPin
from app.models import WorkspaceConnection, WorkspaceConnectionSecret
from app.services.connections.visibility import provider_allowed
from app.services.task_parameters import parse_step_parameters
from app.types import ActionType
from app.utils.crypto import decrypt_secret


@dataclass(frozen=True)
class StepOutput:
    output: list
    count: int
    links: tuple[dict, ...] = ()
    references: tuple[dict, ...] = ()
    coverage: tuple[dict, ...] = ()
    effect_preview: dict | None = None
    evidence: list | None = None
    truncated: bool = False


class _Headers(list):
    """The requested window can match more UIDs than the admitted read bound."""

    truncated: bool = False


_UID = re.compile(rb"\bUID (\d+)\b", re.I)
# Envelope fields only: the sender, recipient, subject, date and Message-ID /
# In-Reply-To that the Messages sink needs. Bodies and attachments are never
# fetched here.
_HEADER = "(UID BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID IN-REPLY-TO)]<0.8192>)"
_MAX_HEADER_BYTES = 8192


def date_window(window, effective_at):
    if window.type == "rolling":
        end = effective_at.date()
        start = end - timedelta(days=window.days - 1)
        return start, end
    if window.type == "since":
        end = max(effective_at.date(), window.start)
        return window.start, end
    return window.start, window.end


def _criteria(window, effective_at):
    if window is None:
        return ("ALL",)
    start, end = date_window(window, effective_at)

    def imap_date(day):
        return f"{day.day:02d}-{imaplib.Months[day.month]}-{day.year:04d}"

    return ("SINCE", imap_date(start), "BEFORE", imap_date(end + timedelta(days=1)))


def _check_imap_denial(status, response):
    if status == "OK":
        return
    for value in response or ():
        if isinstance(value, bytes) and value.upper().startswith((b"[NOPERM]", b"[AUTHORIZATIONFAILED]")):
            raise ImapSyncError("folder_access_denied")
        if isinstance(value, bytes) and value.upper().startswith((b"[AUTHENTICATIONFAILED]", b"[EXPIRED]")):
            raise ImapSyncError("authentication_failed")


def _read_folder(provider, login, password, folder, limit, criteria, *, auth_method="app_password"):
    """Fetch only the newest matching UIDs in the selected folder without changing flags."""
    if auth_method == "oauth2":
        client = _open_pinned_imap_client(provider, login, password, auth_method=auth_method)
    else:
        client = _open_pinned_imap_client(provider, login, password)
    try:
        status, _ = client.select(f'"{folder}"', readonly=True)
        if status != "OK":
            # SELECT can conceal permission loss behind a generic NO.
            raise ImapSyncError("folder_access_denied")
        validity = (client.untagged_responses.get("UIDVALIDITY") or [b""])[-1]
        if not isinstance(validity, bytes) or not validity.isdigit() or int(validity) <= 0:
            raise ImapSyncError("invalid_uidvalidity")
        status, response = client.uid("SEARCH", None, *criteria)
        _check_imap_denial(status, response)
        if status != "OK" or not response or not isinstance(response[0], bytes):
            raise ImapSyncError("header_search_failed")
        raw_ids = response[0].split()
        if any(not item.isdigit() or len(item) > 10 for item in raw_ids):
            raise ImapSyncError("invalid_uid")
        matches = sorted({int(item) for item in raw_ids})
        if matches and (matches[0] == 0 or matches[-1] > 4294967295):
            raise ImapSyncError("invalid_uid")
        rows = _Headers()
        rows.truncated = len(matches) > limit
        uids = matches[-limit:]
        for start in range(0, len(uids), 32):
            batch = uids[start : start + 32]
            status, data = client.uid("FETCH", ",".join(map(str, batch)), _HEADER)
            _check_imap_denial(status, data)
            if status != "OK":
                raise ImapSyncError("header_fetch_failed")
            fetched = set()
            for item in data:
                if not isinstance(item, tuple):
                    continue
                descriptor, header = item
                match = _UID.search(descriptor)
                uid = int(match.group(1)) if match else None
                if (
                    uid not in batch
                    or uid in fetched
                    or not isinstance(header, bytes)
                    or len(header) > _MAX_HEADER_BYTES
                ):
                    raise ImapSyncError("invalid_header_response")
                fetched.add(uid)
                rows.append((int(validity), uid, *_envelope(header)))
            if fetched != set(batch):
                raise ImapSyncError("incomplete_header_read")
        return rows
    finally:
        _close_imap_client(client)


def _envelope(header):
    """Return the bounded metadata of one fetched header.

    A sender key is meaningful only when exactly one address is present. Multiple
    or missing addresses keep the message apart per upstream identifier, so a
    display name never becomes identity evidence. The first ``To`` address is the
    counterpart of an outbound message and the counterpart key of a sent folder,
    matching the incremental sync.
    """
    parsed = message_from_bytes(header)
    addresses = getaddresses(parsed.get_all("From", []))
    if len(addresses) == 1:
        name, address = addresses[0]
        sender = f"{name.strip()} <{address}>" if name.strip() else address.strip()
    else:
        sender = ""
    recipient = ""
    for name, address in getaddresses(parsed.get_all("To", [])):
        if address.strip():
            recipient = f"{name.strip()} <{address}>" if name.strip() else address.strip()
            break
    subject = (_decode_mime_header(parsed.get("Subject")) or "").strip()[:512]
    try:
        sent_at = parsedate_to_datetime(parsed.get("Date"))
    except (TypeError, ValueError):
        sent_at = None
    if sent_at is not None and sent_at.tzinfo is None:
        sent_at = sent_at.replace(tzinfo=timezone.utc)
    from app.services.communications.ingest import normalize_message_id

    external = (parsed.get("Message-ID") or "").strip()[:255] or None
    in_reply_to = normalize_message_id(parsed.get("In-Reply-To")) or None
    return sender[:512], recipient[:512], subject, sent_at, external, in_reply_to


async def read_headers(session, context, step, inputs, resources):
    from app.services.task_run_worker import TaskRunStopped, TaskStepUnavailable

    binding = next(binding for binding in context.plan.bindings if binding.name == step.bindings[0])
    selection = binding.selection()
    if not any(
        r.tenant_id == context.tenant_id
        and r.actor_id == context.principal_id
        and r.selection == selection
        and r.capability_id == binding.capability
        for r in resources
    ):
        raise PermissionError("resource_unavailable")
    connection = await session.scalar(
        select(WorkspaceConnection)
        .where(
            WorkspaceConnection.id == selection.resource_id,
            WorkspaceConnection.tenant_id == context.tenant_id,
            WorkspaceConnection.owner_user_id == context.principal_id,
            WorkspaceConnection.is_active.is_(True),
            WorkspaceConnection.state == "verified",
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if (
        connection is None
        or binding.capability != f"{connection.provider_id}.headers.read"
        or not supports_header_read(connection)
        or selection.workspace_account != WorkspaceAccountPin.from_connection(connection)
        or selection.path not in get_imap_folders(connection)
    ):
        raise PermissionError("resource_unavailable")
    (folder,) = validate_folder_list([selection.path])
    if not await provider_allowed(session, context.principal_id, connection.provider_id, config=connection.config):
        raise PermissionError("resource_unavailable")
    if connection.auth_method == "oauth2":
        try:
            password = await header_access_token(session, connection)
        except ImapSyncError:
            raise TaskRunStopped("reauth_required", auth_provider=connection.provider_id) from None
    else:
        ciphertext = await session.scalar(
            select(WorkspaceConnectionSecret.secret_encrypted)
            .where(WorkspaceConnectionSecret.connection_id == connection.id)
            .with_for_update(read=True)
        )
        try:
            password = decrypt_secret(ciphertext) if ciphertext else ""
        except (ValueError, RuntimeError):
            password = ""
    if not password:
        raise TaskRunStopped("reauth_required", auth_provider=connection.provider_id)
    login = str((connection.config or {}).get("account_login") or connection.account_key)
    parameters = parse_step_parameters(step.operation, step.parameters) if step.parameters is not None else step
    try:
        rows = await asyncio.to_thread(
            _read_folder,
            connection.provider_id,
            login,
            password,
            folder,
            parameters.max_items,
            _criteria(parameters.window, context.effective_at),
            **({"auth_method": "oauth2"} if connection.auth_method == "oauth2" else {}),
        )
    except ImapSyncError as error:
        if error.code == "folder_access_denied":
            raise TaskRunStopped("task_authorization_lost") from None
        if error.code == "authentication_failed":
            raise TaskRunStopped("reauth_required", auth_provider=connection.provider_id) from None
        raise TaskStepUnavailable("header_read_unavailable") from None
    except (imaplib.IMAP4.error, OSError):
        raise TaskStepUnavailable("header_read_unavailable") from None
    output = []
    for validity, uid, sender, recipient, subject, sent_at, external, in_reply_to in rows:
        # Direction follows the incremental sync: a sent folder or an owner-authored
        # message is outbound. The counterpart keys the group, so an inbound sender
        # and the sent reply to that same address share one account-scoped key.
        direction = infer_direction(folder=folder, account_email=login, sender=sender)
        counterpart = sender if direction == "inbound" else recipient
        # A sender key is meaningful only inside its original account. An
        # anonymous or ambiguous sender stays separate for each message.
        key = [context.tenant_id, connection.id, counterpart or [folder, validity, uid]]
        digest = hmac.new(settings.SECRET_KEY.encode(), json.dumps(key).encode(), hashlib.sha256).hexdigest()
        output.append(
            [
                connection.id,
                folder,
                validity,
                uid,
                digest,
                sender,
                recipient,
                subject,
                sent_at.astimezone(timezone.utc).isoformat() if sent_at is not None else None,
                external,
                in_reply_to,
                direction,
            ]
        )
    return StepOutput(output, len(output), truncated=getattr(rows, "truncated", False))


async def group_by_sender(session, context, step, inputs, resources):
    """Group rows by their account-scoped sender key, keeping first-seen order.

    Overlapping reads (the same binding read twice, or two windows that share a
    message) carry the same ``(connection, folder, uidvalidity, uid)``; only the
    first occurrence survives so a group never repeats a message.
    """
    groups = {}
    origins = {}
    producers = context.input_producers["mail"] if context is not None else range(len(inputs["mail"]))
    for name, source in zip(producers, inputs["mail"], strict=True):
        for row in source:
            identity = tuple(row[:4])
            if identity not in origins:
                groups.setdefault(row[4], []).append(row)
                origins[identity] = []
            origins[identity].append(name)
    output = [[sender, rows] for sender, rows in sorted(groups.items())]
    # The read step resolves to exactly one pinned folder in this revision.
    # Never persist a sender hash or envelope in the durable evidence.
    evidence = [[[row[2], row[3], origins[tuple(row[:4])]] for row in rows] for _, rows in output]
    return StepOutput(output, len(output), evidence=evidence)


def _upstream_mailboxes(plan, step, snapshot):
    """(read step name, admitted mailbox) pairs feeding this sink, in walk order.

    Coverage rows are seeded from the run snapshot rather than from the stored rows:
    a mailbox that answered with zero envelopes contributes no row to the upstream
    output, and only the admitted pins know that this plan read it at all. The
    step name is returned so the sink can ask the run which reads actually
    completed: a failed read under ``continue_partial`` is not a successful empty
    source. Walking the step inputs keeps the seeds to the mailboxes this sink
    actually consumes.
    """
    steps = {item.name: item for item in plan.steps}
    pending = [step]
    seen = set()
    mailboxes = []
    while pending:
        current = pending.pop()
        for names in current.inputs.values():
            for name in names:
                upstream = steps.get(name)
                if upstream is None or name in seen:
                    continue
                seen.add(name)
                pending.append(upstream)
                if upstream.operation == "mail.read_headers":
                    mailboxes.extend(
                        (name, saved) for saved in (snapshot.get("correspondence_accounts") or {}).get(name, ())
                    )
    return mailboxes


async def store_groups(session, context, step, inputs, resources):
    """Persist grouped header envelopes into Messages; the receipt carries IDs only.

    Each envelope is upserted through the shared ``ingest()`` path under its
    source account, so a repeated run or a replayed checkpoint creates nothing
    new. A verified contact identity unifies one sender across accounts exactly
    as the saved-metadata grouping does; every other group stays scoped to the
    account-scoped sender key produced upstream. A sender that did not resolve
    to exactly one address is stored without a sender under its own account
    key and counted as ``ambiguous`` in the per-account coverage instead of
    being dropped. Direction is carried from the read (``outbound`` for a sent
    folder or an owner-authored message), so a sent reply is never stored as an
    inbound message from the owner. Every group is ordered by ``sent_at`` with
    the message ID as the stable tiebreak. Run artifacts hold message IDs only:
    Messages links are projected at read time under current account rights.
    """
    from app.core.pii import decrypt_pii
    from app.models.contacts.core import ContactIdentity
    from app.models.managers.unified_message_manager import require_message_permission
    from app.models.planner import TaskRun
    from app.services.communications.ingest import IngestMessageInput, ingest
    from app.services.task_run_worker import MAX_CHECKPOINT_BYTES, TaskRunStopped

    require_message_permission(ActionType.CREATE)
    run = await session.scalar(
        select(TaskRun).where(
            TaskRun.id == context.run_id,
            TaskRun.tenant_id == context.tenant_id,
        )
    )
    snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
    stored = []  # (account-scoped key, contact_id, sent_at, message_id)
    seen_threads: set[tuple[int, int]] = set()
    outcomes = (run.result or {}).get("steps", {})
    seeds = _upstream_mailboxes(context.plan, step, snapshot)
    completed = {int(saved["id"]) for name, saved in seeds if (outcomes.get(name) or {}).get("status") == "done"}
    accounts = {}  # connection_id -> per-account coverage of this sink
    for _, saved in seeds:
        connection_id = int(saved["id"])
        if connection_id in accounts:
            continue
        accounts[connection_id] = (
            {"connection_id": connection_id, "status": "stored", "count": 0, "created": 0, "ambiguous": 0}
            if connection_id in completed
            else {"connection_id": connection_id, "count": 0, "status": "unavailable"}
        )
    for upstream in inputs["groups"]:
        for sender_key, rows in upstream:
            for row in rows:
                (
                    connection_id,
                    folder,
                    validity,
                    uid,
                    _digest,
                    sender,
                    recipient,
                    subject,
                    sent_at,
                    external,
                    in_reply_to,
                    direction,
                ) = row
                account = accounts.setdefault(
                    int(connection_id),
                    {"connection_id": int(connection_id), "status": "stored", "count": 0, "created": 0, "ambiguous": 0},
                )
                if account["status"] != "stored":
                    # A stored row proves its read completed; never keep a failed-read
                    # seed for a mailbox whose envelopes the sink actually consumed.
                    account.update({"status": "stored", "count": 0, "created": 0, "ambiguous": 0})
                result = await ingest(
                    session,
                    IngestMessageInput(
                        connection_id=int(connection_id),
                        channel="email",
                        original_id=f"{folder}:{validity}:{uid}",
                        direction=direction,
                        sent_at=datetime.fromisoformat(sent_at) if sent_at else context.effective_at,
                        subject=subject or None,
                        sender=sender or None,
                        recipient=recipient or None,
                        external_message_id=external,
                        in_reply_to=in_reply_to,
                        dedupe_by_external_message_id_hash=True,
                    ),
                )
                account["count"] += 1
                account["created"] += 1 if result.created else 0
                counterpart = sender if direction == "inbound" else recipient
                if not counterpart:
                    account["ambiguous"] += 1
                if result.thread is not None and result.thread.id is not None:
                    seen_threads.add((int(connection_id), int(result.thread.id)))
                stored.append(
                    ((int(connection_id), sender_key), result.contact_id, result.message.sent_at, result.message.id)
                )
    contacts = {contact_id for _, contact_id, _, _ in stored if contact_id is not None}
    verified = set()
    if contacts:
        verified = set(
            (
                await session.scalars(
                    select(ContactIdentity.contact_id).where(
                        ContactIdentity.tenant_id == context.tenant_id,
                        ContactIdentity.contact_id.in_(contacts),
                        ContactIdentity.verified.is_(True),
                    )
                )
            ).all()
        )
    groups = {}
    for account_key, contact_id, sent_at, message_id in stored:
        key = ("contact", contact_id) if contact_id in verified else account_key
        groups.setdefault(key, []).append((sent_at, message_id))
    references = tuple(
        {"kind": "message_group", "message_ids": [message_id for _, message_id in sorted(ids)]}
        for ids in groups.values()
    )
    thread_refs = [[cid, tid] for cid, tid in sorted(seen_threads)]
    if (
        len(json.dumps(references).encode()) > MAX_CHECKPOINT_BYTES
        or len(json.dumps(thread_refs).encode()) > MAX_CHECKPOINT_BYTES
    ):
        raise TaskRunStopped("task_checkpoint_limit")
    return StepOutput(thread_refs, len(groups), references=references, coverage=tuple(accounts.values()))


async def social_read(session, context, step, inputs, resources):
    from app.services.task_run_social import read_posts

    return await read_posts(session, context, step, inputs, resources)


async def social_analyze(session, context, step, inputs, resources):
    from app.services.task_run_social import analyze_posts

    return await analyze_posts(session, context, step, inputs, resources)


async def social_digest(session, context, step, inputs, resources):
    from app.services.task_run_social import build_digest

    return await build_digest(session, context, step, inputs, resources)


async def read_connected(session, context, step, inputs, resources):
    from app.services.task_run_correspondence import read_connected as read

    return await read(session, context, step, inputs, resources)


async def group_connected_messages(session, context, step, inputs, resources):
    from app.services.task_run_correspondence import group_connected_messages as group

    return await group(session, context, step, inputs, resources)


async def triage_messages(session, context, step, inputs, resources):
    from app.services.task_run_correspondence import triage_messages as triage

    return await triage(session, context, step, inputs, resources)


async def list_disk_folder(session, context, step, inputs, resources):
    from app.services.task_run_disk import list_disk_folder as read

    return await read(session, context, step, inputs, resources)


async def web_search(session, context, step, inputs, resources):
    from app.services.task_run_web import search_pages

    return await search_pages(session, context, step, inputs, resources)


async def web_fetch(session, context, step, inputs, resources):
    from app.services.task_run_web import fetch_pages

    return await fetch_pages(session, context, step, inputs, resources)


async def web_analyze(session, context, step, inputs, resources):
    from app.services.task_run_web import analyze_pages

    return await analyze_pages(session, context, step, inputs, resources)


async def read_crm(session, context, step, inputs, resources):
    from app.services.task_run_crm import read_crm as read

    return await read(session, context, step, inputs, resources)


async def read_planner_calendar(session, context, step, inputs, resources):
    from app.services.work_sources.runtime import read_planner_calendar as read

    return await read(session, context, step, inputs, resources)


async def adopt_contact_profiles(session, context, step, inputs, resources):
    from app.core.pii import decrypt_pii
    from app.jobs.progress import current_claim
    from app.services.contacts.shared_profiles import (
        ShareUnavailable,
        apply_shared_contact_profile,
        resolve_shared_contact_profile,
    )
    from app.services.execution_plan_contracts import ExecutionPlanError
    from app.services.task_contact_evidence import (
        ContactEvidenceUnavailable,
        apply_selected_contact_grants,
        collect_contact_evidence,
        validate_contact_reader_scopes,
    )
    from app.services.task_execution_plans import execution_plan_service
    from app.services.task_run_admission import authorize_task_run
    from app.services.task_run_worker import TaskRunStopped, _locked_run

    if not getattr(settings, "CONTACT_PROFILE_SHARING_ENABLED", False):
        raise TaskRunStopped("contact_evidence_unavailable")
    # The standard step authorization has already validated membership and
    # upstream bindings. Recheck the current revision and acquired generation
    # before the first share writer, and use the same worker transaction.
    from app.models.planner import TaskRun

    candidate = await session.scalar(
        select(TaskRun).where(TaskRun.id == context.run_id, TaskRun.tenant_id == context.tenant_id)
    )
    if candidate is None or candidate.principal_id != context.principal_id:
        raise TaskRunStopped("task_authorization_lost")
    task = await authorize_task_run(session, candidate.task_id, lock=True, member_channel="web")
    run = await _locked_run(session, current_claim())
    if run.task_id != task.id or (run.id, run.tenant_id, run.principal_id, run.job_id) != (
        context.run_id,
        context.tenant_id,
        context.principal_id,
        context.job_id,
    ):
        raise TaskRunStopped("task_authorization_lost")
    live = await execution_plan_service._revision(session, task)
    if live is None or live.revision != run.revision or task.status in {"done", "cancelled"}:
        raise TaskRunStopped("task_authorization_lost")
    snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
    if snapshot.get("plan") != context.plan.model_dump(mode="json"):
        raise TaskRunStopped("contact_evidence_unavailable")
    try:
        await validate_contact_reader_scopes(
            session,
            run.tenant_id,
            run.principal_id,
            context.plan,
            step,
            admitted=snapshot.get("correspondence_accounts") or {},
        )
        evidence = collect_contact_evidence(
            run=run,
            snapshot=snapshot,
            step_name=step.name,
            producer_names=context.input_producers["messages"],
            outputs=inputs["messages"],
        )
        parameters = parse_step_parameters(step.operation, step.parameters)
        count = await apply_selected_contact_grants(
            session,
            evidence=evidence,
            refs=parameters.grant_refs,
            resolve_grant=resolve_shared_contact_profile,
            apply_grant=apply_shared_contact_profile,
            tenant_id=run.tenant_id,
            principal_id=run.principal_id,
        )
    except (ShareUnavailable, ContactEvidenceUnavailable, PermissionError, ExecutionPlanError):
        raise TaskRunStopped("contact_evidence_unavailable") from None
    return StepOutput([], count)


OPERATIONS = MappingProxyType(
    {
        "web.search": web_search,
        "web.fetch": web_fetch,
        "web.analyze": web_analyze,
        "messages.read_connected": read_connected,
        "messages.group_by_sender": group_connected_messages,
        "messages.triage": triage_messages,
        "social.collect": social_read,
        "social.cached": social_read,
        "social.analyze": social_analyze,
        "social.digest": social_digest,
        "mail.read_headers": read_headers,
        "mail.group_by_sender": group_by_sender,
        "messages.store_groups": store_groups,
        "contacts.adopt_profiles": adopt_contact_profiles,
        "disk.list_folder": list_disk_folder,
        "crm.read": read_crm,
        "planner.read_calendar": read_planner_calendar,
    }
)
