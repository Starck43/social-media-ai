"""Tasks integration for pre-provisioned, actor-delegated provider grants.

No request-supplied transport, URL, credentials or releases. No provider transport
is installed by default. Local acceptance injects only a synthetic HTTP boundary.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.database import async_session_maker
from app.core.permissions import get_current_user, has_permission
from app.integrations.catalog import CATALOG_VERSION, JIRA_CLOUD, SLACK
from app.integrations.external_tasks.contract import ExternalTaskError, ProviderUnavailable, SourceAvailability
from app.integrations.external_tasks.gateway import Grant, Installation
from app.integrations.external_tasks.jira import JiraAdapter
from app.integrations.external_tasks.slack import SlackContext
from app.integrations.external_tasks.transitions import TRANSITION_CAPABILITY
from app.integrations.external_tasks.worklist import JiraTasks
from app.integrations.oauth.service import OAuthFlowError, decode_secret_bundle
from app.models import SourceObject, Task, TaskSourceLink, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.workspace_connection_manager import _authorize, _connection
from app.services.commands.ledger import _is_capability_enabled, command_ledger
from app.services.commands.registry import get_capability
from app.services.connections.visibility import hidden_providers
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.types import ActionType


def _installation(row):
    profile = {JIRA_CLOUD.id: JIRA_CLOUD, SLACK.id: SLACK}.get(row.provider_id)
    cfg = row.config or {}
    if (
        profile is None
        or row.auth_method != profile.auth_type
        or row.platform != profile.platform
        or row.schema_version != CATALOG_VERSION
        or row.state != "verified"
        or not row.is_active
        or not isinstance(cfg, dict)
        or not all(isinstance(cfg.get(k), str) and cfg[k] for k in ("namespace", "subject", "hostname"))
        or row.account_key != f"{cfg['namespace']}:{cfg['subject']}"
    ):
        raise ProviderUnavailable(SourceAvailability.REAUTH_REQUIRED)
    return Installation(
        row.tenant_id, row.owner_user_id, row.id, row.provider_id, cfg["namespace"], cfg["subject"], cfg["hostname"]
    )


class WorkspaceGateway:
    """Load the operator's transport and verified OAuth material only for the current actor."""

    def __init__(self, transport):
        self.transport = transport

    async def _authorize_installation(self, session, installation):
        i = installation
        if self.transport is None or not has_permission(get_current_user(), "source", ActionType.VIEW):
            raise ProviderUnavailable()
        await _authorize(session, i.tenant_id, i.actor_id, require_source_view=True)
        row = await _connection(session, i.tenant_id, i.actor_id, i.connection_id)
        if _installation(row) != i:
            raise ProviderUnavailable(SourceAvailability.REAUTH_REQUIRED)
        secret = await session.scalar(
            select(WorkspaceConnectionSecret.secret_encrypted).where(
                WorkspaceConnectionSecret.connection_id == i.connection_id
            )
        )
        try:
            bundle = decode_secret_bundle(secret)
            if datetime.fromisoformat(bundle["expires_at"]) <= datetime.now(timezone.utc):
                raise ValueError
            scopes = frozenset(bundle["scope"].replace(",", " ").split())
            resources = row.config["resources"]
            if not isinstance(resources, list) or not all(isinstance(k, str) and k for k in resources):
                raise ValueError
        except (OAuthFlowError, ValueError, KeyError, TypeError, AttributeError):
            raise ProviderUnavailable(SourceAvailability.REAUTH_REQUIRED) from None
        released = (
            i.provider == JIRA_CLOUD.id
            and self.transport.transition_released(i) is True
            and _is_capability_enabled(get_capability(TRANSITION_CAPABILITY))
            and has_permission(get_current_user(), "botaction", ActionType.CREATE)
        )
        return (
            Grant(i, scopes, frozenset(resources), row.config.get("write_consent") is True, released),
            bundle["access_token"],
        )

    async def resolve(self, installation):
        async with async_session_maker() as session, session.begin():
            grant, _ = await self._authorize_installation(session, installation)
            return grant

    async def request(self, installation, method, url, *, expected, params=None, json=None):
        # Hold the same authorization locks across one bounded provider call, not the whole flow.
        async with async_session_maker() as session, session.begin():
            grant, token = await self._authorize_installation(session, installation)
            if grant != expected:
                raise ProviderUnavailable(SourceAvailability.REAUTH_REQUIRED)
            if installation.provider == JIRA_CLOUD.id:
                if (
                    not url.startswith(f"https://api.atlassian.com/ex/jira/{installation.namespace}/rest/api/3/")
                    or "read:jira-work" not in grant.scopes
                ):
                    raise ProviderUnavailable(SourceAvailability.REAUTH_REQUIRED)
            elif (
                method != "GET"
                or url
                not in {
                    "https://slack.com/api/" + op for op in ("auth.test", "conversations.info", "conversations.history")
                }
                or (params and params.get("channel") not in grant.resources)
            ):
                raise ProviderUnavailable(SourceAvailability.REAUTH_REQUIRED)
            if method == "POST" and not (
                grant.released and grant.consent and {"read:jira-work", "write:jira-work"} <= grant.scopes
            ):
                raise ProviderUnavailable(SourceAvailability.REAUTH_REQUIRED)
            return await self.transport.request(installation, method, url, token=token, params=params, json=json)


async def installations(transport):
    if transport is None or not has_permission(get_current_user(), "source", ActionType.VIEW):
        return {}
    async with async_session_maker() as session, session.begin():
        tenant, actor, _ = await task_service.action_actor(session, ActionType.VIEW)
        await _authorize(session, tenant, actor, require_source_view=True)
        visible = {JIRA_CLOUD.id, SLACK.id} - await hidden_providers(session, actor)
        rows = await session.scalars(
            select(WorkspaceConnection)
            .where(
                WorkspaceConnection.tenant_id == tenant,
                WorkspaceConnection.owner_user_id == actor,
                WorkspaceConnection.provider_id.in_(visible),
                WorkspaceConnection.is_active.is_(True),
            )
            .order_by(WorkspaceConnection.id)
        )
        result = {}
        for row in rows:
            try:
                result[row.id] = _installation(row)
            except ProviderUnavailable:
                continue
        return result


async def jira_window(gateway, installed, connection):
    installation = installed.get(connection)
    if not installation or installation.provider != JIRA_CLOUD.id:
        raise ProviderUnavailable()
    return JiraTasks(JiraAdapter(gateway, await gateway.resolve(installation)), command_ledger)


async def _source(session, i, key):
    # The unique tenant/connection/external_id constraint makes link confirmation replay-safe.
    stmt = insert(SourceObject).values(tenant_id=i.tenant_id, connection_id=i.connection_id, external_id=key)
    await session.execute(stmt.on_conflict_do_nothing(constraint="uq_source_object_identity"))
    return await session.scalar(
        select(SourceObject.id)
        .where(
            SourceObject.tenant_id == i.tenant_id,
            SourceObject.connection_id == i.connection_id,
            SourceObject.external_id == key,
        )
        .with_for_update()
    )


async def save_context(gateway, slack, message, *, issue=None, title=None):
    """Atomic private follow-up or explicit local provenance edge, never both."""
    i = slack.installation
    async with async_session_maker() as session, session.begin():
        tenant, actor, _ = await task_service.action_actor(session, ActionType.UPDATE if issue else ActionType.CREATE)
        if (tenant, actor) != (i.tenant_id, i.actor_id) or message.ref.connection_id != i.connection_id:
            raise PermissionError
        slack_grant, _ = await gateway._authorize_installation(session, i)
        if message.ref != slack.parse(message.permalink) or message.ref.channel not in slack_grant.resources:
            raise PermissionError
        if issue:
            # One qualified reference per Slack → Jira edge. Neither item is mirrored as a local task.
            jira_grant, _ = await gateway._authorize_installation(session, issue[0])
            JiraAdapter(gateway, jira_grant).issue_id(issue[1])
            if "read:jira-work" not in jira_grant.scopes:
                raise PermissionError
            await _source(session, i, f"jira-link:{issue[1].key}:{message.ref.key}")
            return None
        source_id = await _source(session, i, message.ref.key)
        task_id = await session.scalar(
            select(Task.id)
            .join(TaskSourceLink, (TaskSourceLink.task_id == Task.id) & (TaskSourceLink.tenant_id == Task.tenant_id))
            .where(
                Task.tenant_id == tenant,
                Task.owner_user_id == actor,
                Task.deleted_at.is_(None),
                TaskSourceLink.source_object_id == source_id,
                TaskSourceLink.relation == "slack_context",
            )
        )
        if task_id is None:
            task = await task_service.create(CreateTask(title=title, visibility="private"), session=session)
            task_id = task.id
            session.add(
                TaskSourceLink(tenant_id=tenant, task_id=task_id, source_object_id=source_id, relation="slack_context")
            )
        return task_id


async def linked_messages(gateway, installed, ref):
    prefix = f"jira-link:{ref.key}:slack:"
    ids = [i.connection_id for i in installed.values() if i.provider == SLACK.id]
    if not ids:
        return []
    async with async_session_maker() as session:
        rows = (
            await session.execute(
                select(SourceObject.connection_id, SourceObject.external_id)
                .where(
                    SourceObject.tenant_id == installed[ref.connection_id].tenant_id,
                    SourceObject.connection_id.in_(ids),
                    SourceObject.external_id.startswith(prefix, autoescape=True),
                )
                .order_by(SourceObject.id.desc())
                .limit(5)
            )
        ).all()
    messages = []
    for connection, key in rows:
        try:
            i = installed[connection]
            team, channel, ts = key.removeprefix(prefix).split(":")
            if team != i.namespace:
                continue
            url = f"https://{i.hostname}/archives/{channel}/p{ts.replace('.','')}"
            messages.append(await SlackContext(gateway, i).resolve(url))
        except (ExternalTaskError, PermissionError, ValueError):
            # Keep the association, but never leak a revoked channel or return cached text.
            messages.append(None)
    return messages
