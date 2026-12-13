"""Jira Cloud 3LO issue adapter for the T11 command and projection contracts."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256

from .contract import (
    AdapterCapabilities,
    Attribution,
    ExternalTaskDetail,
    ExternalTaskError,
    ExternalTaskPage,
    ExternalTaskRef,
    ExternalTaskSummary,
    ProviderUnavailable,
    SourceAvailability,
    TransitionOption,
    TransitionOutcome,
    TransitionResult,
)
from .gateway import Gateway, Grant, read, require
from .transitions import WriteGate

READ = "read:jira-work"
WRITE = "write:jira-work"
_FIELDS = "summary,status,project,assignee,reporter,updated"
_NUMBER = re.compile(r"[1-9][0-9]{0,19}")


def _number(value: str) -> str:
    if not isinstance(value, str) or not _NUMBER.fullmatch(value):
        raise ExternalTaskError("invalid_jira_id")
    return value


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 1024:
        raise ExternalTaskError("invalid_jira_response")
    return value


class JiraAdapter:
    """One explicitly selected Jira account/site. Issue keys are display links, never identity."""

    def __init__(self, gateway: Gateway, grant: Grant):
        self.gateway = gateway
        self.resources = grant.resources
        self.installation = i = grant.installation
        if (
            i.provider != "jira_cloud"
            or not re.fullmatch(r"[a-zA-Z0-9-]{1,64}", i.namespace)
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}\.atlassian\.net", i.hostname)
        ):
            raise ExternalTaskError("invalid_jira_installation")
        self.base = f"https://api.atlassian.com/ex/jira/{i.namespace}/rest/api/3"
        self.capabilities = AdapterCapabilities(transition=True, released=grant.released)

    def ref(self, issue_id: str) -> ExternalTaskRef:
        return ExternalTaskRef(self.installation.connection_id, f"{self.installation.namespace}:{_number(issue_id)}")

    def issue_id(self, ref: ExternalTaskRef) -> str:
        value = ref.external_id.rsplit(":", 1)[-1]
        if self.ref(value) != ref:
            raise ExternalTaskError("jira_site_mismatch")
        return value

    async def _grant(self) -> Grant:
        grant = await require(self.gateway, self.installation, READ)
        if grant.resources != self.resources or not grant.resources or len(grant.resources) > 100:
            raise ProviderUnavailable(SourceAvailability.REAUTH_REQUIRED)
        return grant

    async def _get(self, path: str, **params):
        return await read(self.gateway, self.installation, self.base + path, params, READ)

    def _summary(self, row, grant) -> ExternalTaskSummary:
        try:
            fields = row["fields"]
            if _number(fields["project"]["id"]) not in grant.resources:
                raise ProviderUnavailable(SourceAvailability.REAUTH_REQUIRED)
            ref = self.ref(row["id"])
            status = fields["status"]
            token = f"{_number(status['id'])}:{_text(fields['updated'])}"
            return ExternalTaskSummary(
                ref,
                _text(fields["summary"]),
                _text(status["name"]),
                Attribution(*((fields.get(key) or {}).get("displayName") for key in ("assignee", "reporter"))),
                (
                    f"https://{self.installation.hostname}/browse/{row['key']}"
                    if re.fullmatch(r"[A-Z][A-Z0-9_]*-\d+", row.get("key", ""))
                    else None
                ),
                datetime.now(timezone.utc),
                token,
            )
        except (KeyError, TypeError, AttributeError):
            raise ExternalTaskError("invalid_jira_response") from None

    async def list_tasks(self, connection_id, *, cursor=None, limit=50, open_only=True) -> ExternalTaskPage:
        if connection_id != self.installation.connection_id or type(limit) is not int or not 1 <= limit <= 100:
            raise ExternalTaskError("invalid_jira_selection")
        if cursor is not None and (not isinstance(cursor, str) or not 0 < len(cursor) <= 2048):
            raise ExternalTaskError("invalid_jira_cursor")
        try:
            grant = await self._grant()
            projects = ",".join(sorted(_number(p) for p in grant.resources))
            jql = f"assignee = currentUser() AND project in ({projects})"
            if open_only:
                jql += " AND statusCategory != Done"
            params = {"jql": jql + " ORDER BY updated DESC, id DESC", "fields": _FIELDS, "maxResults": limit}
            if cursor:
                params["nextPageToken"] = cursor
            page = await self._get("/search/jql", **params)
            grant = await self._grant()
            rows = page.get("issues")
            nxt = page.get("nextPageToken")
            if (
                not isinstance(rows, list)
                or len(rows) > limit
                or (nxt is not None and (not isinstance(nxt, str) or not 0 < len(nxt) <= 2048 or nxt == cursor))
            ):
                raise ExternalTaskError("invalid_jira_page")
            return ExternalTaskPage(tuple(self._summary(row, grant) for row in rows), nxt)
        except ExternalTaskError as exc:
            return ExternalTaskPage(
                availability=getattr(exc, "availability", SourceAvailability.PROVIDER_ERROR), error_code=exc.code
            )

    async def gate(self, detail: ExternalTaskDetail) -> WriteGate:
        self.issue_id(detail.summary.ref)
        grant = await self._grant()
        enabled = grant.released and grant.consent and WRITE in grant.scopes
        return WriteGate(enabled, frozenset(t.code for t in detail.offered_transitions) if enabled else frozenset())

    async def get_task(self, ref: ExternalTaskRef) -> ExternalTaskDetail:
        path = "/issue/" + self.issue_id(ref)
        await self._grant()
        row = await self._get(path, fields=_FIELDS)
        grant = await self._grant()
        summary = self._summary(row, grant)
        if summary.ref != ref:
            raise ExternalTaskError("jira_issue_mismatch")
        if not (grant.released and grant.consent and WRITE in grant.scopes):
            return ExternalTaskDetail(summary)
        data = await self._get(path + "/transitions", expand="transitions.fields")
        options = []
        for option in data.get("transitions") or ():
            if (
                not isinstance(option, dict)
                or option.get("isAvailable") is False
                or option.get("hasScreen")
                or option.get("fields")
            ):
                continue
            target = option.get("to") or {}
            if not isinstance(target, dict) or not target.get("name"):
                continue
            options.append(
                TransitionOption(_number(option.get("id")), _text(option.get("name")), _text(target["name"]))
            )
        # A workflow edit can retarget an unchanged transition code without touching the issue.
        if len({option.code for option in options}) != len(options):
            raise ExternalTaskError("invalid_jira_response")
        fingerprint = sha256(repr(sorted((t.code, t.label, t.to_status) for t in options)).encode()).hexdigest()
        return ExternalTaskDetail(
            replace(summary, conflict_token=f"{summary.conflict_token}:{fingerprint}"), tuple(options)
        )

    async def transition(self, ref, transition_code, *, conflict_token, idempotency_key) -> TransitionResult:
        # Jira does not provide generic idempotency/CAS for this operation. The ledger owns the
        # key and the claim; compare exact issue state and workflow immediately before one POST.
        from .transitions import authorized_transitions

        detail = await self.get_task(ref)
        if not conflict_token or detail.summary.conflict_token != conflict_token:
            return TransitionResult(TransitionOutcome.CONFLICT)
        current = await self._grant()
        options = authorized_transitions(self, detail, await self.gate(detail))
        choice = next((t for t in options if t.code == transition_code), None)
        if choice is None:
            return TransitionResult(TransitionOutcome.REJECTED)
        url = f"{self.base}/issue/{self.issue_id(ref)}/transitions"
        try:
            response = await self.gateway.request(
                self.installation, "POST", url, expected=current, json={"transition": {"id": choice.code}}
            )
            if response.status == 409:
                return TransitionResult(TransitionOutcome.CONFLICT)
            if response.status in (400, 401, 403, 404, 422, 429):
                return TransitionResult(TransitionOutcome.REJECTED)
            if response.status != 204:
                return TransitionResult(TransitionOutcome.UNKNOWN)
            refreshed = (await self.get_task(ref)).summary
        except (OSError, ValueError, ExternalTaskError, PermissionError):
            return TransitionResult(TransitionOutcome.UNKNOWN)
        if refreshed.conflict_token == conflict_token or refreshed.status != choice.to_status:
            return TransitionResult(TransitionOutcome.UNKNOWN)
        return TransitionResult(
            TransitionOutcome.SUCCEEDED, receipt=f"jira:{idempotency_key}", new_conflict_token=refreshed.conflict_token
        )
