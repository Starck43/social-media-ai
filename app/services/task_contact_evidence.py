"""Bind contact-adoption candidates to a selected, completed canonical message read.

A candidate proves read provenance only. It never confers permission to publish
private evidence, merge contacts, send messages or mutate consent.
"""

import hashlib
import json
from dataclasses import dataclass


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
    history_pin: str | None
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
    sink = steps.get(step_name) or {}
    _require(sink.get("operation") == "contacts.adopt_profiles")
    declared = tuple((sink.get("inputs") or {}).get("messages", ()))
    _require(bool(declared) and declared == tuple(producer_names) and len(set(declared)) == len(declared))
    _require(len(outputs) == len(declared))
    states = (run.result or {}).get("steps", {})
    pinned = snapshot.get("correspondence_accounts") or {}
    found = {}
    for name, rows in zip(declared, outputs, strict=True):
        source = steps.get(name) or {}
        _require(source.get("operation") == "messages.read_connected" and source.get("account_scope") == "selected")
        _require((states.get(name) or {}).get("status") == "done")
        selected = source.get("connection_ids") or []
        _require(bool(selected) and all(_positive(value) for value in selected) and len(selected) == len(set(selected)))
        accounts = {}
        for account in pinned.get(name, ()):
            account_id = account.get("id")
            pin = account.get("pin")
            history_pin = account.get("history_pin")
            _require(_positive(account_id) and account_id not in accounts and _pin(pin))
            _require(history_pin is None or _pin(history_pin))
            _require(not account.get("vk_history_grant"))
            accounts[account_id] = (pin, history_pin)
        _require(set(accounts) == set(selected))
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
    grant_id: int


def select_contact_grants(evidence, selections):
    """Join explicit saved grants to admitted observations, never discover them.

    The task's saved revision must nominate each grant/message pair; a connector
    read alone provides no permission. The resolver still must prove the grant
    covers this exact source/actor/account and current target before any write.
    Unselected evidence is intentionally ignored, not inferred to be shared.
    """
    candidates = {}
    for item in evidence:
        _require(item.message_id not in candidates or candidates[item.message_id] == item)
        candidates[item.message_id] = item
    _require(isinstance(selections, (list, tuple)) and 0 < len(selections) <= 100)
    messages = set()
    grants = set()
    selected = []
    for selection in selections:
        _require(isinstance(selection, dict) and set(selection) == {"message_id", "grant_id"})
        message_id, grant_id = selection["message_id"], selection["grant_id"]
        _require(_positive(message_id) and message_id in candidates and message_id not in messages)
        _require(_positive(grant_id) and grant_id not in grants)
        messages.add(message_id)
        grants.add(grant_id)
        selected.append(SelectedContactGrant(candidates[message_id], grant_id))
    return tuple(selected)
