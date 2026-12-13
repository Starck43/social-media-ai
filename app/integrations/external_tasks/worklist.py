"""Provider-backed Tasks flow, shared by the web surface and contract tests."""

from __future__ import annotations

from hashlib import sha256

from .contract import ExternalTaskError, ProviderConflict
from .jira import JiraAdapter
from .transitions import TRANSITION_CAPABILITY, authorized_transitions, ledger_adapter, upstream_transition_preview


class JiraTasks:
    def __init__(self, adapter: JiraAdapter, ledger):
        self.adapter = adapter
        self.ledger = ledger

    async def open(self, ref):
        detail = await self.adapter.get_task(ref)
        gate = await self.adapter.gate(detail)
        return detail.summary, authorized_transitions(self.adapter, detail, gate)

    async def preview(self, ref, code: str, seen_token: str):
        detail = await self.adapter.get_task(ref)
        if not seen_token or detail.summary.conflict_token != seen_token:
            raise ProviderConflict()
        options = authorized_transitions(self.adapter, detail, await self.adapter.gate(detail))
        selected = next((option for option in options if option.code == code), None)
        if selected is None:
            raise ExternalTaskError("transition_not_permitted")
        payload = upstream_transition_preview(detail, selected)
        # One preview for one actor/target/version/operation, even across a double submit.
        key = sha256(f"{ref.key}/{seen_token}/{code}/{selected.to_status}".encode()).hexdigest()
        command = await self.ledger.preview_command(
            capability=TRANSITION_CAPABILITY,
            idempotency_key="jira:" + key,
            target_refs=[ref.key],
            payload=payload,
            connection_id=ref.connection_id,
            preview_snapshot={"summary": "Jira: изменение статуса", "targets_count": 1},
        )
        if command["state"] != "previewed":
            raise ExternalTaskError("transition_already_submitted")
        return {"id": command["id"], "hash": command["payload_hash"], "summary": detail.summary, "option": selected}

    async def submit(self, ref, command_id: int, expected_hash: str):
        command = await self.ledger.get_command(command_id)
        actor = self.adapter.installation
        if (
            command["tenant_id"] != actor.tenant_id
            or command["actor_user_id"] != actor.actor_id
            or command["capability"] != TRANSITION_CAPABILITY
            or command["connection_id"] != actor.connection_id
            or command["target_refs"] != [ref.key]
            or command["payload_hash"] != expected_hash
            or command["state"] != "previewed"
        ):
            raise ExternalTaskError("invalid_transition_approval")
        await self.ledger.approve_command(command_id, expected_payload_hash=expected_hash)

        async def execute(cmd, targets):
            if (
                cmd.actor_user_id != actor.actor_id
                or cmd.tenant_id != actor.tenant_id
                or cmd.connection_id != actor.connection_id
                or cmd.payload_hash != expected_hash
                or len(targets) != 1
                or targets[0].target_ref != ref.key
            ):
                raise ExternalTaskError("invalid_transition_approval")
            detail = await self.adapter.get_task(ref)
            gate = await self.adapter.gate(detail)
            options = authorized_transitions(self.adapter, detail, gate)
            if not any(upstream_transition_preview(detail, option) == cmd.payload for option in options):
                raise ProviderConflict()
            return await ledger_adapter(self.adapter, lambda _: gate)(cmd, targets)

        # The real ledger records ambiguous acknowledgement as unknown and refuses replay.
        result = await self.ledger.execute_command(command_id, adapter=execute)
        if result["state"] != "succeeded":
            raise ExternalTaskError("jira_transition_not_confirmed")
        return (await self.adapter.get_task(ref)).summary
