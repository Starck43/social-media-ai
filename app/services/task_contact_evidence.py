"""Bind contact-adoption candidates to a selected, completed canonical message read.

A candidate proves read provenance only. It never confers permission to publish
private evidence, merge contacts, send messages or mutate consent.
"""

import hashlib
import json
from dataclasses import dataclass
from uuid import UUID


class ContactEvidenceUnavailable(ValueError):
    """Malformed, incomplete or unpinned evidence; do not disclose details."""


@dataclass(frozen=True)
class PinnedContactEvidence:
    tenant_id: int
    principal_id: int
    task_id: int
    run_id: int
    revision: int
    step_name: str
    connection_id: int
    account_pin: str
    history_pin: str
    message_id: int
    thread_id: int | None

    @property
    def evidence_key(self) -> str:
        """Stable across retry, not across actors, revisions or operations."""
        material = (
            self.tenant_id,
            self.principal_id,
            self.task_id,
            self.run_id,
            self.revision,
            self.step_name,
            self.connection_id,
            self.account_pin,
            self.history_pin,
            self.message_id,
            self.thread_id,
        )
        return hashlib.sha256(json.dumps(material, separators=(",", ":")).encode()).hexdigest()


def _require(condition):
    if not condition:
        raise ContactEvidenceUnavailable("contact_evidence_unavailable")


def _positive(value):
    return type(value) is int and value > 0


def _pin(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def validate_selected_account_pins(selected, accounts):
    """Fail closed on any unsupported, duplicate, missing or malformed selected account."""
    _require(bool(selected) and all(_positive(value) for value in selected) and len(selected) == len(set(selected)))
    pins = {}
    for account in accounts:
        _require(isinstance(account, dict))
        account_id = account.get("id")
        pin = account.get("pin")
        history_pin = account.get("history_pin")
        _require(_positive(account_id) and account_id not in pins and _pin(pin) and _pin(history_pin))
        _require(not account.get("vk_history_grant"))
        pins[account_id] = (pin, history_pin)
    _require(set(pins) == set(selected))
    return pins


def contact_reader_names(plan):
    """The only producer scopes that must use the direct-mail profile contract."""
    return {
        name
        for step in plan.steps
        if step.operation == "contacts.adopt_profiles"
        for name in step.inputs["messages"]
    }


async def validate_contact_reader_scopes(session, tenant_id, principal_id, plan, step, *, admitted=None):
    """Revalidate all selected readers; compare the admitted full pin set at execution."""
    from app.services.task_run_correspondence import account_scope

    steps = {producer.name: producer for producer in plan.steps}
    accounts = set()
    for name in step.inputs["messages"]:
        producer = steps[name]
        _require(producer.operation == "messages.read_connected" and producer.account_scope == "selected")
        current = validate_selected_account_pins(
            producer.connection_ids,
            await account_scope(session, tenant_id, principal_id, producer, direct_mail_only=True),
        )
        if admitted is not None:
            _require(current == validate_selected_account_pins(producer.connection_ids, admitted.get(name, ())))
        accounts.update((connection_id, *pins) for connection_id, pins in current.items())
    return accounts


def collect_contact_evidence(*, run, snapshot, step_name, producer_names, outputs):
    """Validate one direct selected messages.read_connected producer per input.

    This is called inside the worker with the locked run and decrypted admitted
    plan/checkpoint, never with a request or model-supplied evidence list.
    The writer must still revalidate the live account and message and positive
    sharing authority in its transaction. Unsupported readers (including VK)
    are refused rather than converted to shareable evidence.
    """
    _require(
        all(
            _positive(getattr(run, field, None)) for field in ("tenant_id", "principal_id", "task_id", "id", "revision")
        )
    )
    plan = snapshot.get("plan") or {}
    steps = {step["name"]: step for step in plan.get("steps", ())}
    _require(len(steps) == len(plan.get("steps", ())))
    sink = steps.get(step_name) or {}
    _require(sink.get("operation") == "contacts.adopt_profiles")
    declared = tuple((sink.get("inputs") or {}).get("messages", ()))
    _require(bool(declared) and declared == tuple(producer_names) and len(set(declared)) == len(declared))
    _require(len(outputs) == len(declared))
    order = tuple(steps)
    _require(all(name in steps and order.index(name) < order.index(step_name) for name in declared))
    states = (run.result or {}).get("steps", {})
    pinned = snapshot.get("correspondence_accounts") or {}
    found = {}
    for name, rows in zip(declared, outputs, strict=True):
        source = steps.get(name) or {}
        _require(source.get("operation") == "messages.read_connected" and source.get("account_scope") == "selected")
        outcome = states.get(name) or {}
        _require(outcome.get("status") == "done")
        _require(type(outcome.get("count")) is int and outcome["count"] == len(rows))
        selected = source.get("connection_ids") or []
        _require(bool(selected) and all(_positive(value) for value in selected) and len(selected) == len(set(selected)))
        accounts = validate_selected_account_pins(selected, pinned.get(name, ()))
        for row in rows:
            _require(isinstance(row, (tuple, list)) and len(row) == 3)
            connection_id, message_id, thread_id = row
            _require(_positive(connection_id) and connection_id in accounts and _positive(message_id))
            _require(thread_id is None or _positive(thread_id))
            account_pin, history_pin = accounts[connection_id]
            candidate = PinnedContactEvidence(
                run.tenant_id,
                run.principal_id,
                run.task_id,
                run.id,
                run.revision,
                step_name,
                connection_id,
                account_pin,
                history_pin,
                message_id,
                thread_id,
            )
            _require(message_id not in found or found[message_id] == candidate)
            found[message_id] = candidate
    return tuple(found.values())


@dataclass(frozen=True)
class SelectedContactGrant:
    evidence: PinnedContactEvidence
    grant_id: str


def validate_contact_grant_refs(refs):
    """Only opaque UUID references belong in the shared task plan."""
    _require(isinstance(refs, (list, tuple)) and 0 < len(refs) <= 100)
    for ref in refs:
        _require(isinstance(ref, str))
        try:
            parsed = UUID(ref)
        except ValueError:
            raise ContactEvidenceUnavailable("contact_evidence_unavailable") from None
        _require(parsed.version == 4 and str(parsed) == ref)
    _require(len(set(refs)) == len(refs))
    return tuple(refs)


async def select_contact_grants(session, *, evidence, refs, resolve_grant, tenant_id, principal_id):
    """Resolve only explicitly saved refs, never select based on private content."""
    refs = validate_contact_grant_refs(refs)
    candidates = {}
    for item in evidence:
        _require(item.tenant_id == tenant_id and item.principal_id == principal_id)
        _require(item.message_id not in candidates or candidates[item.message_id] == item)
        candidates[item.message_id] = item
    _require(bool(candidates))
    selected = []
    seen_messages = set()
    for ref in refs:
        resolved = await resolve_grant(
            session, grant_id=ref, expected_workspace_id=tenant_id, expected_principal_id=principal_id
        )
        _require(isinstance(resolved, dict) and resolved.get("grant_id") == ref)
        message_id = resolved.get("message_id")
        _require(_positive(message_id) and message_id in candidates and message_id not in seen_messages)
        candidate = candidates[message_id]
        _require(
            resolved.get("connection_id") == candidate.connection_id
            and resolved.get("account_pin") == candidate.account_pin
            and resolved.get("history_pin") == candidate.history_pin
        )
        seen_messages.add(message_id)
        selected.append(SelectedContactGrant(candidate, ref))
    return tuple(selected)


async def apply_selected_contact_grants(
    session, *, evidence, refs, resolve_grant, apply_grant, tenant_id, principal_id
):
    """Resolve all grants before applying, atomically in the caller's transaction.

    The F2 writer must again verify share authorization, lock the grant and
    target and apply only an explicitly approved target grant. Ambiguous
    provider evidence has no durable authorized decision contract yet and is
    refused; a bare review_required status must never count as success.
    No source IDs, grant IDs or contact IDs enter the generic task result.
    An error escapes the transaction.
    """
    selected = await select_contact_grants(
        session,
        evidence=evidence,
        refs=refs,
        resolve_grant=resolve_grant,
        tenant_id=tenant_id,
        principal_id=principal_id,
    )
    for item in selected:
        candidate = item.evidence
        result = await apply_grant(
            session,
            grant_id=item.grant_id,
            expected_workspace_id=candidate.tenant_id,
            expected_connection_id=candidate.connection_id,
            expected_message_id=candidate.message_id,
            expected_account_pin=candidate.account_pin,
            expected_history_pin=candidate.history_pin,
            expected_principal_id=candidate.principal_id,
            task_id=candidate.task_id,
            run_id=candidate.run_id,
            revision=candidate.revision,
            step_name=candidate.step_name,
            idempotency_key=hashlib.sha256(f"{candidate.evidence_key}:{item.grant_id}".encode()).hexdigest(),
        )
        _require(
            isinstance(result, dict)
            and result.get("grant_id") == item.grant_id
            and result.get("status") in {"applied", "already_applied"}
        )
    # This is the saved selection count, not a count of inferred private data.
    return len(selected)


async def validate_plan_contact_grants(session, identity, plan, step):
    """Preview/publication/admission only: resolve opaque refs and selected sources."""
    from app.core.config import settings
    from app.services.contacts.shared_profiles import ShareUnavailable, resolve_shared_contact_profile
    from app.services.execution_plan_contracts import ExecutionPlanError
    from app.services.task_parameters import parse_step_parameters
    if not getattr(settings, "CONTACT_PROFILE_SHARING_ENABLED", False):
        raise ExecutionPlanError("sink_unavailable")
    tenant_id, principal_id = identity[:2]
    try:
        accounts = await validate_contact_reader_scopes(session, tenant_id, principal_id, plan, step)
        refs = parse_step_parameters(step.operation, step.parameters).grant_refs
        seen = set()
        for ref in refs:
            resolved = await resolve_shared_contact_profile(
                session, grant_id=ref, expected_workspace_id=tenant_id, expected_principal_id=principal_id
            )
            _require(
                isinstance(resolved, dict)
                and resolved.get("grant_id") == ref
                and _positive(resolved.get("message_id"))
                and resolved["message_id"] not in seen
                and (resolved.get("connection_id"), resolved.get("account_pin"), resolved.get("history_pin"))
                in accounts
            )
            seen.add(resolved["message_id"])
    except (ShareUnavailable, ContactEvidenceUnavailable, PermissionError):
        raise ExecutionPlanError("sink_unavailable") from None
