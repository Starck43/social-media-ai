"""Tenant/actor fenced calendar orchestration with source-owned schedules.

Locks follow the planner actor -> workspace -> connection -> event order. Provider
writes use the existing command ledger with a committed, non-retryable claim.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from contextlib import AsyncExitStack
from datetime import date, datetime, timezone

from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker, with_db_session
from app.integrations.calendar.caldav import YandexCalendar
from app.integrations.calendar.google import GoogleCalendar
from app.integrations.calendar.yandex_rest import YandexRestCalendar
from app.integrations.oauth.google_origin import google_origin
from app.integrations.oauth.service import OAuthFlowError, WorkspaceOAuthService, decode_secret_bundle
from app.models import ActionAuditEvent, BusinessCommand, Tenant, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.actions.business_command import BusinessCommandTarget
from app.models.calendar import CalendarChoice, CalendarEvent, SourceObject
from app.models.planner import TaskSourceLink
from app.services.calendar.contracts import CalendarError, EventInput, PreconditionFailed, ReauthRequired, WriteRefused
from app.services.commands.ledger import (
    BusinessCommandLedger,
    CommandDenied,
    _is_capability_enabled,
    _verify_member_grant,
)
from app.services.commands.registry import canonical_payload_hash, get_capability
from app.services.connections.visibility import hidden_providers, provider_allowed
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable, planner_service
from app.types import ActionType
from app.utils.crypto import decrypt_secret, encrypt_secret

PROVIDERS = ("google_calendar", "yandex_calendar")
CAPABILITY = "calendar.event_write.v1"
PENDING_CREATE = "pending-create:"


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def calendar_revision(tenant_id, actor_id, connection_ids, provider="yandex_calendar"):
    """Bind service-wide disconnect to the provider connections the owner saw."""
    return digest([provider, tenant_id, actor_id, sorted(connection_ids)])


def event_view(row):
    return {
        "id": row.id,
        "task_id": row.task_id,
        "state": row.state,
        "origin": row.origin,
        "version": row.version,
        "conflict": json.loads(row.conflict_encrypted) if row.conflict_encrypted else None,
    }


class CalendarService:
    def __init__(self, *, adapter_factory=None, oauth=None):
        self.adapter_factory = adapter_factory
        self.oauth = oauth or WorkspaceOAuthService()
        self.ledger = BusinessCommandLedger()

    async def _connection(self, session, connection_id, identity, *, verified=True):
        row = await session.scalar(
            select(WorkspaceConnection)
            .where(
                WorkspaceConnection.tenant_id == identity[0],
                WorkspaceConnection.owner_user_id == identity[1],
                WorkspaceConnection.id == connection_id,
                WorkspaceConnection.provider_id.in_(PROVIDERS),
            )
            .with_for_update()
        )
        if row is None or not await provider_allowed(session, identity[1], row.provider_id):
            raise PlannerUnavailable("calendar_unavailable")
        if verified and (not row.is_active or row.state != "verified"):
            raise CalendarError("source_unavailable")
        return row

    async def _adapter(self, session, conn, identity):
        if self.adapter_factory is not None:
            return self.adapter_factory(conn)
        if conn.provider_id == "google_calendar":
            try:
                await self.oauth.refresh_tokens(
                    tenant_id=identity[0],
                    actor_id=identity[1],
                    connection_id=conn.id,
                    method_id=conn.auth_method,
                    session=session,
                )
            except OAuthFlowError as exc:
                if exc.code == "oauth_reauth_required":
                    conn.state = "reauth"
                    raise ReauthRequired() from None
                raise CalendarError() from None
        secret = await session.get(WorkspaceConnectionSecret, conn.id)
        if secret is None or not secret.secret_encrypted:
            conn.state = "reauth"
            raise ReauthRequired()
        if conn.provider_id == "google_calendar":
            bundle = decode_secret_bundle(secret.secret_encrypted)
            return GoogleCalendar(bundle["access_token"], conn.config["calendar_id"])
        if conn.provider_id == "yandex_calendar" and conn.auth_method == "oauth2":
            from app.services.connections.provider_oauth import ProviderOAuthError, resolve_oauth_access_token

            try:
                access_token = await resolve_oauth_access_token(session, conn)
            except ProviderOAuthError:
                conn.state = "reauth"
                raise ReauthRequired() from None
            if conn.config.get("calendar_api") == "rest":
                return YandexRestCalendar(access_token, conn.config["calendar_id"])
            return YandexCalendar("", "", conn.config["calendar_id"], oauth_token=access_token)
        bundle = json.loads(decrypt_secret(secret.secret_encrypted))
        return YandexCalendar(bundle["login"], bundle["password"], conn.config["calendar_id"])

    async def _choice(self, session, identity):
        row = await session.scalar(
            select(CalendarChoice)
            .where(CalendarChoice.tenant_id == identity[0], CalendarChoice.owner_user_id == identity[1])
            .with_for_update()
        )
        if row is None:
            row = CalendarChoice(tenant_id=identity[0], owner_user_id=identity[1])
            session.add(row)
            await session.flush()
        return row

    @with_db_session
    async def connect_google(self, request, session):
        identity = await planner_service._actor(session, ActionType.CREATE)
        if not await provider_allowed(session, identity[1], "google_calendar"):
            raise PlannerUnavailable("calendar_unavailable")
        base = google_origin(settings.PUBLIC_BASE_URL)
        if not base:
            raise CalendarError("calendar_oauth_not_configured")
        if request.connection_id is not None:
            conn = await self._connection(session, request.connection_id, identity, verified=False)
            if (
                not conn.is_active
                or conn.provider_id != "google_calendar"
                or conn.config["calendar_id"] != request.calendar_id
            ):
                raise PlannerConflict("calendar_identity_immutable")
        # The callback remains authenticated and binds state to actor/workspace.
        result = await self.oauth.start_authorization(
            tenant_id=identity[0],
            actor_id=identity[1],
            provider_id="google_calendar",
            method_id="oauth2_readonly" if request.read_only else "oauth2",
            connection_id=request.connection_id,
            account_key="calendar:" + uuid.uuid4().hex,
            config_overrides={
                "calendar_id": request.calendar_id,
                "read_only": request.read_only,
                "write_consent": request.write_consent,
                "consented_by": identity[1],
            },
            redirect_uri=base + "/settings/oauth/google_calendar/callback",
            session=session,
        )
        conn = await self._connection(session, result["connection_id"], identity, verified=False)
        # A cancelled grant must leave the active method and consent unchanged.
        conn.config = {
            **conn.config,
            "oauth_state_hash": digest(result["state"]),
            "pending_google_method": "oauth2_readonly" if request.read_only else "oauth2",
        }
        await self._choice(session, identity)  # Never choose by creation order.
        return {
            "connection_id": result["connection_id"],
            "authorize_url": result["authorize_url"],
            "state": result["state"],
        }

    @with_db_session
    async def callback_google(self, request, session):
        identity = await planner_service._actor(session, ActionType.CREATE)
        connection_id = request.connection_id
        if connection_id is None:
            connection_id = await session.scalar(
                select(WorkspaceConnection.id).where(
                    WorkspaceConnection.tenant_id == identity[0],
                    WorkspaceConnection.owner_user_id == identity[1],
                    WorkspaceConnection.provider_id == "google_calendar",
                    WorkspaceConnection.config["oauth_state_hash"].as_string() == digest(request.state),
                )
            )
        conn = await self._connection(session, connection_id, identity, verified=False)
        method = conn.config.get("pending_google_method")
        if (
            conn.provider_id != "google_calendar"
            or not conn.is_active
            or conn.config.get("oauth_state_hash") != digest(request.state)
            or method not in {"oauth2", "oauth2_readonly"}
        ):
            raise PermissionError("calendar_denied")
        await self.oauth.complete_callback(
            tenant_id=identity[0],
            actor_id=identity[1],
            provider_id=conn.provider_id,
            method_id=method,
            state_token=request.state,
            code=request.code,
            expected_connection_id=conn.id,
            session=session,
        )
        config = dict(conn.config)
        config.pop("oauth_state_hash", None)
        config.pop("pending_google_method", None)
        conn.auth_method = method
        conn.config = dict(
            config, read_only=method == "oauth2_readonly", write_consent=method == "oauth2", consented_by=identity[1]
        )
        return {"connection_id": conn.id, "state": conn.state}

    @with_db_session
    async def discover_yandex(self, request, session):
        identity = await planner_service._actor(session, ActionType.CREATE)
        if not await provider_allowed(session, identity[1], "yandex_calendar"):
            raise PlannerUnavailable("calendar_unavailable")
        adapter = YandexCalendar(request.login, request.app_password, "/")
        return {"items": await adapter.discover()}

    @with_db_session
    async def connect_yandex(self, request, session):
        identity = await planner_service._actor(session, ActionType.CREATE)
        if not await provider_allowed(session, identity[1], "yandex_calendar"):
            raise PlannerUnavailable("calendar_unavailable")
        adapter = YandexCalendar(request.login, request.app_password, request.calendar_id)
        conn = None
        if request.connection_id is not None:
            conn = await self._connection(session, request.connection_id, identity, verified=False)
            if (
                conn.provider_id != "yandex_calendar"
                or conn.auth_method != "app_password"
                or conn.config["calendar_id"] != adapter.path
            ):
                raise PlannerConflict("calendar_identity_immutable")
        calendars = await adapter.discover()
        if adapter.path not in {item["id"] for item in calendars}:
            raise PlannerUnavailable("calendar_unavailable")
        if conn is not None:
            conn.is_active, conn.state = True, "verified"
            conn.config = {
                **conn.config,
                "read_only": request.read_only,
                "write_consent": request.write_consent,
                "consented_by": identity[1],
            }
            secret = await session.get(WorkspaceConnectionSecret, conn.id)
            if secret is None:
                secret = WorkspaceConnectionSecret(connection_id=conn.id)
                session.add(secret)
            secret.secret_encrypted = encrypt_secret(
                encoded({"login": request.login, "password": request.app_password})
            )
            return {"connection_id": conn.id, "state": conn.state}
        conn = WorkspaceConnection(
            tenant_id=identity[0],
            owner_user_id=identity[1],
            platform="calendar",
            provider_id="yandex_calendar",
            auth_method="app_password",
            schema_version=1,
            label="Yandex Calendar",
            account_key="calendar:" + uuid.uuid4().hex,
            is_active=True,
            state="verified",
            config={
                "calendar_id": adapter.path,
                "read_only": request.read_only,
                "write_consent": request.write_consent,
                "consented_by": identity[1],
            },
        )
        session.add(conn)
        await session.flush()
        session.add(
            WorkspaceConnectionSecret(
                connection_id=conn.id,
                secret_encrypted=encrypt_secret(encoded({"login": request.login, "password": request.app_password})),
            )
        )
        await self._choice(session, identity)
        return {"connection_id": conn.id, "state": conn.state}

    @with_db_session
    async def connections(self, session):
        identity = await planner_service._actor(session, ActionType.VIEW)
        rows = list(
            (
                await session.scalars(
                    select(WorkspaceConnection)
                    .where(
                        WorkspaceConnection.tenant_id == identity[0],
                        WorkspaceConnection.owner_user_id == identity[1],
                        WorkspaceConnection.provider_id.in_(
                            set(PROVIDERS) - await hidden_providers(session, identity[1])
                        ),
                        WorkspaceConnection.is_active.is_(True),
                    )
                    .order_by(WorkspaceConnection.id)
                )
            ).all()
        )
        choice = await session.scalar(
            select(CalendarChoice).where(
                CalendarChoice.tenant_id == identity[0], CalendarChoice.owner_user_id == identity[1]
            )
        )
        selected = choice.connection_id if choice is not None else None
        if selected not in {r.id for r in rows}:
            selected = None
        return {
            "items": [
                {
                    "id": r.id,
                    "provider": r.provider_id,
                    "auth_method": r.auth_method,
                    "state": r.state,
                    "calendar_id": r.config["calendar_id"],
                    "calendar_label": (
                        r.label if r.config.get("calendar_api") == "rest" or r.config.get("google_primary") else None
                    ),
                    "read_only": r.config["read_only"],
                }
                for r in rows
            ],
            "selected_connection_id": selected,
            "choice_required": bool(rows) and selected is None,
        }

    @with_db_session
    async def choose(self, connection_id, session):
        identity = await planner_service._actor(session, ActionType.UPDATE)
        conn = await self._connection(session, connection_id, identity)
        choice = await self._choice(session, identity)
        choice.connection_id = conn.id
        return {"selected_connection_id": conn.id}

    @with_db_session
    async def disconnect(self, connection_id, session):
        identity = await planner_service._actor(session, ActionType.DELETE)
        conn = await self._connection(session, connection_id, identity, verified=False)
        await self._disable_calendar(session, conn, await self._choice(session, identity))
        return {"connection_id": conn.id, "state": conn.state}

    @staticmethod
    async def _disable_calendar(session, conn, choice):
        conn.is_active, conn.state = False, "disabled"
        secret = await session.get(WorkspaceConnectionSecret, conn.id)
        if secret is not None:
            secret.secret_encrypted = ""
        if choice.connection_id == conn.id:
            choice.connection_id = None

    async def disconnect_yandex(self, revision):
        return await self.disconnect_provider("yandex_calendar", revision)

    @with_db_session
    async def disconnect_provider(self, provider, revision, session):
        if provider not in {"google_calendar", "yandex_calendar"}:
            raise PlannerUnavailable("calendar_unavailable")
        identity = await planner_service._actor(session, ActionType.DELETE, member_channel="web")
        tenant_id, actor_id, _ = identity
        if not await provider_allowed(session, actor_id, provider):
            raise PlannerUnavailable("calendar_unavailable")
        rows = list(
            await session.scalars(
                select(WorkspaceConnection)
                .where(
                    WorkspaceConnection.tenant_id == tenant_id,
                    WorkspaceConnection.owner_user_id == actor_id,
                    WorkspaceConnection.provider_id == provider,
                    WorkspaceConnection.is_active.is_(True),
                )
                .order_by(WorkspaceConnection.id)
                .with_for_update()
            )
        )
        if not rows or revision != calendar_revision(tenant_id, actor_id, (row.id for row in rows), provider):
            raise PlannerConflict("calendar_list_changed")
        choice = await self._choice(session, identity)
        for row in rows:
            await self._disable_calendar(session, row, choice)

    async def _event(self, session, event_id, conn):
        row = await session.scalar(
            select(CalendarEvent)
            .join(SourceObject, CalendarEvent.source_object_id == SourceObject.id)
            .where(
                CalendarEvent.tenant_id == conn.tenant_id,
                CalendarEvent.id == event_id,
                SourceObject.tenant_id == conn.tenant_id,
                SourceObject.connection_id == conn.id,
            )
            .with_for_update(of=CalendarEvent)
        )
        if row is None:
            raise PlannerUnavailable("calendar_unavailable")
        source = await session.scalar(
            select(SourceObject).where(
                SourceObject.tenant_id == conn.tenant_id, SourceObject.id == row.source_object_id
            )
        )
        return row, source

    async def _audit(self, session, event, identity, operation="event_update"):
        await ActionAuditEvent.objects.record_success(
            session=session,
            actor_kind="user",
            actor_id=identity[1],
            action="calendar." + operation,
            resource_kind="event",
            resource_id=event.id,
        )

    @staticmethod
    def _conflict(row, remote, task=None):
        row.state = "conflict"
        # Only exceptional evidence is retained locally, encrypted at rest.
        row.conflict_encrypted = encoded(
            {
                "remote": remote,
                "local": json.loads(row.proposal_encrypted) if row.proposal_encrypted else None,
                "task_version": None if task is None else task.version,
                "planner": (
                    None
                    if task is None
                    else {
                        "title": task.title_encrypted,
                        "description": task.description_encrypted,
                        "due_at": task.due_at.isoformat() if task.due_at else None,
                        "due_date": task.due_date.isoformat() if task.due_date else None,
                        "timezone": task.timezone,
                        "recurrence": task.recurrence,
                    }
                ),
            }
        )
        row.version += 1

    @with_db_session
    async def sync(self, connection_id, session):
        identity = await planner_service._actor(session, ActionType.UPDATE)
        conn = await self._connection(session, connection_id, identity)
        try:
            adapter = await self._adapter(session, conn, identity)
            items, cursor = await adapter.pull(conn.config.get("cursor"))
        except ReauthRequired:
            conn.state = "reauth"
            return {"state": "reauth", "events": 0}
        except CalendarError:
            # Never empty the calendar or advance the cursor on partial failure.
            return {"state": "source_unavailable", "events": 0}
        count = 0
        for item in items:
            source = await session.scalar(
                select(SourceObject).where(
                    SourceObject.tenant_id == identity[0],
                    SourceObject.connection_id == conn.id,
                    SourceObject.external_id == item["external_id"],
                )
            )
            if source is None:
                source = SourceObject(tenant_id=identity[0], connection_id=conn.id, external_id=item["external_id"])
                session.add(source)
                await session.flush()
            row = await session.scalar(
                select(CalendarEvent)
                .where(CalendarEvent.tenant_id == identity[0], CalendarEvent.source_object_id == source.id)
                .with_for_update()
            )
            if row is None:
                row = CalendarEvent(
                    tenant_id=identity[0], source_object_id=source.id, origin="external", state="synced", version=1
                )
                session.add(row)
                await session.flush()
            task = (
                None if row.task_id is None else await planner_service._task(session, row.task_id, identity, lock=True)
            )
            local_changed = row.proposal_encrypted is not None or (
                task is not None and task.version != row.task_version
            )
            if row.state == "unknown":
                # A provider observation is not authorization to resend an unknown command.
                continue
            if item["deleted"] or (row.etag is not None and row.etag != item["etag"] and local_changed):
                self._conflict(row, item, task)
            elif row.state != "conflict":
                row.etag = item["etag"]
                if task is not None:
                    row.task_version = task.version
                row.version += 1
            await self._audit(session, row, identity)
            count += 1
        conn.config = {**conn.config, "cursor": cursor, "last_sync": datetime.now(timezone.utc).isoformat()}
        return {"state": "synced", "events": count}

    @with_db_session
    async def events(self, session, *, connection_id=None, limit=50, before_id=None):
        identity = await planner_service._actor(session, ActionType.VIEW)
        if connection_id is None:
            choice = await session.scalar(
                select(CalendarChoice).where(
                    CalendarChoice.tenant_id == identity[0], CalendarChoice.owner_user_id == identity[1]
                )
            )
            if choice is None or choice.connection_id is None:
                raise PlannerConflict("calendar_choice_required")
            connection_id = choice.connection_id
        conn = await self._connection(session, connection_id, identity)
        query = (
            select(CalendarEvent)
            .join(SourceObject, CalendarEvent.source_object_id == SourceObject.id)
            .where(
                CalendarEvent.tenant_id == identity[0],
                SourceObject.tenant_id == identity[0],
                SourceObject.connection_id == conn.id,
            )
        )
        if conn.config.get("calendar_api") == "rest":
            # A timed-out create has no provider identifier. Never try to read
            # its provisional local key, or infer a match from an event title.
            query = query.where(~SourceObject.external_id.startswith(PENDING_CREATE))
        if before_id is not None:
            query = query.where(CalendarEvent.id < before_id)
        rows = list((await session.scalars(query.order_by(CalendarEvent.id.desc()).limit(limit + 1))).all())
        try:
            adapter = await self._adapter(session, conn, identity)
            if not rows and before_id is None:
                # An empty identity inventory is not proof of an empty source.
                # Confirm availability before displaying an empty calendar; a
                # non-empty provider requires discovery sync, not a false empty.
                discovered, _ = await adapter.pull(None)
                if any(not item["deleted"] for item in discovered):
                    return {"state": "sync_required", "items": None, "next_before_id": None}
            result = []
            for row in rows[:limit]:
                _, source = await self._event(session, row.id, conn)
                try:
                    remote = await adapter.read(source.external_id)
                except CalendarError as exc:
                    if exc.code != "event_missing":
                        raise
                    remote = {"deleted": True}
                result.append({**event_view(row), "source": remote})
            return {
                "state": "available",
                "items": result,
                "next_before_id": rows[limit - 1].id if len(rows) > limit else None,
            }
        except ReauthRequired:
            conn.state = "reauth"
            return {"state": "reauth", "items": None, "next_before_id": None}
        except CalendarError:
            return {"state": "source_unavailable", "items": None, "next_before_id": None}

    @with_db_session
    async def events_range(self, session, *, start, end):
        """Read a bounded range for the selected calendar. Manual CalDAV retains its paginated view."""
        identity = await planner_service._actor(session, ActionType.VIEW)
        choice = await session.scalar(
            select(CalendarChoice).where(
                CalendarChoice.tenant_id == identity[0], CalendarChoice.owner_user_id == identity[1]
            )
        )
        if choice is None or choice.connection_id is None:
            raise PlannerConflict("calendar_choice_required")
        conn = await self._connection(session, choice.connection_id, identity, verified=False)
        if not conn.is_active:
            return {"state": "source_unavailable", "items": None, "complete": False}
        if conn.state == "reauth":
            return {"state": "reauth", "items": None, "complete": False}
        if conn.state != "verified":
            return {"state": "source_unavailable", "items": None, "complete": False}
        if conn.provider_id != "google_calendar" and not (
            conn.provider_id == "yandex_calendar"
            and conn.auth_method == "oauth2"
            and conn.config.get("calendar_api") == "rest"
        ):
            return {"state": "range_unavailable", "items": None, "complete": False, "connection_id": conn.id}
        try:
            adapter = await self._adapter(session, conn, identity)
            result = await adapter.range_events(start=start, end=end)
            return {"state": "available", **result, "connection_id": conn.id}
        except ReauthRequired:
            conn.state = "reauth"
            return {"state": "reauth", "items": None, "complete": False}
        except CalendarError as exc:
            if exc.code == "calendar_range_unavailable":
                return {"state": "range_unavailable", "items": None, "complete": False, "connection_id": conn.id}
            return {"state": "source_unavailable", "items": None, "complete": False}

    @staticmethod
    def _writable(conn, identity, *, task_create=False):
        if conn.config.get("calendar_api") == "rest" and (
            not task_create
            or conn.provider_id != "yandex_calendar"
            or conn.auth_method != "oauth2"
            or conn.owner_user_id != identity[1]
            or not settings.CALENDAR_EVENT_WRITE_ENABLED
        ):
            raise PermissionError("calendar_consent_required")
        if (
            conn.config.get("read_only") is not False
            or conn.config.get("write_consent") is not True
            or conn.config.get("consented_by") != identity[1]
        ):
            raise PermissionError("calendar_consent_required")

    @with_db_session
    async def preview(self, request, idempotency_key, session):
        identity = await planner_service._actor(session, ActionType.UPDATE)
        conn = await self._connection(session, request.connection_id, identity)
        if conn.config.get("calendar_api") == "rest" or request.operation != "resolve_remote":
            self._writable(conn, identity)
        choice = await self._choice(session, identity)
        if choice.connection_id != conn.id:
            raise PlannerConflict("calendar_choice_required")
        # Serializing on the workspace makes idempotency lookup/creation atomic.
        existing = await session.scalar(
            select(BusinessCommand).where(
                BusinessCommand.tenant_id == identity[0],
                BusinessCommand.actor_user_id == identity[1],
                BusinessCommand.capability == CAPABILITY,
                BusinessCommand.idempotency_key == idempotency_key,
            )
        )
        fingerprint = digest(request.model_dump(mode="json"))
        if existing is not None:
            if existing.payload.get("request_hash") != fingerprint:
                raise PlannerConflict("calendar_idempotency_conflict")
            return await self.ledger.get_command(existing.id, session=session)
        task = (
            None
            if request.task_id is None
            else await planner_service._task(session, request.task_id, identity, lock=True)
        )
        if request.event_id is None:
            linked = await session.scalar(
                select(CalendarEvent.id).where(CalendarEvent.tenant_id == identity[0], CalendarEvent.task_id == task.id)
            )
            if linked is not None:
                raise PlannerConflict("calendar_task_already_linked")
            row = await self._new_event(session, conn, task_version=task.version, planner_task_id=task.id)
        else:
            row, source = await self._event(session, request.event_id, conn)
            if row.task_id is None and await session.scalar(
                select(TaskSourceLink.id)
                .where(
                    TaskSourceLink.tenant_id == identity[0],
                    TaskSourceLink.source_object_id == source.id,
                    TaskSourceLink.relation == "calendar_event",
                )
                .limit(1)
            ):
                raise PlannerConflict("calendar_task_binding")
            if task is not None and task.id != row.task_id:
                raise PlannerConflict("calendar_task_binding")
            task = (
                None if row.task_id is None else await planner_service._task(session, row.task_id, identity, lock=True)
            )
        if row.state == "unknown" and request.operation == "resolve_remote":
            # Recovery is an explicitly approved read/accept decision, never a
            # retry of the uncertain provider write. Retain its old command.
            adapter = await self._adapter(session, conn, identity)
            try:
                observed = await adapter.read(source.external_id)
            except CalendarError as exc:
                if exc.code != "event_missing":
                    raise
                observed = {"deleted": True, "etag": None, "payload": {}}
            self._conflict(row, observed, task)
        if row.state in {"unknown", "deleted"}:
            raise PlannerConflict("calendar_event_not_editable")
        if row.state == "conflict" and request.operation not in {"resolve_local", "resolve_remote"}:
            raise PlannerConflict("calendar_resolution_required")
        if row.state != "conflict" and request.operation in {"resolve_local", "resolve_remote"}:
            raise PlannerConflict("calendar_no_conflict")
        row.proposal_encrypted = request.event.model_dump_json() if request.event else None
        return await self._preview_command(
            session, conn, row, request.operation, idempotency_key, fingerprint, None if task is None else task.version
        )

    @staticmethod
    async def _new_event(session, conn, *, task_version, planner_task_id=None):
        external_id = uuid.uuid4().hex
        if conn.config.get("calendar_api") == "rest":
            external_id = PENDING_CREATE + external_id
        elif conn.provider_id != "google_calendar":
            external_id = conn.config["calendar_id"] + external_id + ".ics"
        source = SourceObject(tenant_id=conn.tenant_id, connection_id=conn.id, external_id=external_id)
        session.add(source)
        await session.flush()
        row = CalendarEvent(
            tenant_id=conn.tenant_id,
            source_object_id=source.id,
            task_id=planner_task_id,
            origin="local",
            state="pending",
            task_version=task_version,
            version=1,
        )
        session.add(row)
        await session.flush()
        return row

    async def _preview_command(
        self, session, conn, row, operation, idempotency_key, fingerprint, task_version, *, canonical_task_id=None
    ):
        row.version += 1
        payload = {
            "event_id": row.id,
            "version": row.version,
            "request_hash": fingerprint,
            "operation": operation,
            "event_hash": digest(json.loads(row.proposal_encrypted)) if row.proposal_encrypted else None,
            "task_version": task_version,
            "etag": row.etag,
        }
        if canonical_task_id is not None:
            payload["canonical_task_id"] = canonical_task_id
        if row.state == "conflict":
            payload["etag"] = json.loads(row.conflict_encrypted)["remote"].get("etag")
        command = await self.ledger.preview_command(
            capability=CAPABILITY,
            idempotency_key=idempotency_key,
            target_refs=["calendar:" + str(row.id)],
            payload=payload,
            connection_id=conn.id,
            preview_snapshot={
                "event_id": row.id,
                "operation": operation,
                "per_item_approval_required": operation != "upsert" or canonical_task_id is not None,
            },
            session=session,
        )
        if operation != "upsert" or canonical_task_id is not None:
            item_command = await session.get(BusinessCommand, command["id"])
            item_command.approval_policy = "per_item"
            command["approval_policy"] = "per_item"
        if operation == "upsert":
            command = await self.ledger.approve_command(
                command["id"], expected_payload_hash=command["payload_hash"], session=session
            )
        return command

    @staticmethod
    async def _bind_rest_receipt(session, row, source, receipt):
        """The receipt transaction holds the same tenant lock as sync.

        An import can run after the durable claim, before POST returns. Only an
        unbound external observation of this exact server UUID can be coalesced.
        Keep the claimed event, command target and canonical task link intact.
        """
        if not source.external_id.startswith(PENDING_CREATE) or row.state != "unknown":
            return False
        other = await session.scalar(
            select(SourceObject)
            .where(
                SourceObject.tenant_id == source.tenant_id,
                SourceObject.connection_id == source.connection_id,
                SourceObject.external_id == receipt,
            )
            .with_for_update()
        )
        if other is not None:
            imported = await session.scalar(
                select(CalendarEvent)
                .where(CalendarEvent.tenant_id == source.tenant_id, CalendarEvent.source_object_id == other.id)
                .with_for_update()
            )
            if (
                other.id < source.id
                or imported is None
                or imported.origin != "external"
                or imported.state != "synced"
                or imported.task_id is not None
                or imported.proposal_encrypted is not None
                or await session.scalar(
                    select(TaskSourceLink.id)
                    .where(TaskSourceLink.tenant_id == source.tenant_id, TaskSourceLink.source_object_id == other.id)
                    .limit(1)
                )
            ):
                return False
            # Deleting only this redundant imported identity cascades to its
            # unbound observation. Flush before reusing the unique external ID.
            row.etag = imported.etag
            await session.delete(other)
            await session.flush()
        source.external_id = receipt
        return True

    async def execute(self, command_id, *, task_event=None, context=None, confirmation=None):
        """Claim durably before I/O; a claimed/unknown command is never sent twice.

        No caller-provided adapter, capability or raw event payload can reach I/O.
        An interrupted final receipt requires reconciliation, not automatic retry.
        """
        from app.services.calendar.task_changes import ChangeRequest, ChangeRevoked, confirm_change

        changing = isinstance(task_event, ChangeRequest)
        dispatch_grant = None
        async with async_session_maker() as session, session.begin(), AsyncExitStack() as claim:
            identity = await planner_service._actor(session, ActionType.UPDATE)
            if task_event is not None:
                from app.services.calendar.task_events import confirm_task_event

                try:
                    command_id, adapter, dispatch_grant = await claim.enter_async_context(
                        (confirm_change if changing else confirm_task_event)(
                            self, session, identity, task_event, context, confirmation
                        )
                    )
                except ReauthRequired:
                    # Preflight did not create an event. Preserve the connection's renewal state.
                    return {"state": "reauth"}
            cmd = await session.scalar(
                select(BusinessCommand)
                .where(
                    BusinessCommand.tenant_id == identity[0],
                    BusinessCommand.id == command_id,
                    BusinessCommand.actor_user_id == identity[1],
                )
                .with_for_update()
            )
            if cmd is None or cmd.capability != CAPABILITY or cmd.state != "approved":
                raise PlannerConflict("calendar_command_unavailable")
            spec = get_capability(CAPABILITY)
            if cmd.payload.get("operation") != "resolve_remote" and not _is_capability_enabled(spec):
                raise CommandDenied("calendar_capability_disabled")
            await _verify_member_grant(session, identity[0], identity[1], spec)
            await _verify_member_grant(session, identity[0], cmd.approved_user_id, spec)
            now = datetime.now(timezone.utc)
            actual = canonical_payload_hash(cmd.capability, list(cmd.target_refs), dict(cmd.payload))
            if (
                actual != cmd.payload_hash
                or actual != cmd.approved_payload_hash
                or cmd.approval_expires_at is None
                or cmd.approval_expires_at <= now
            ):
                raise CommandDenied("calendar_approval_invalid")
            conn = await self._connection(session, cmd.connection_id, identity)
            rest_create = not changing and conn.config.get("calendar_api") == "rest"
            if rest_create or cmd.payload.get("operation") != "resolve_remote":
                self._writable(
                    conn,
                    identity,
                    task_create=changing or (task_event is not None and cmd.payload.get("operation") == "upsert"),
                )
            if task_event is None:
                if "canonical_task_id" in cmd.payload:
                    raise PlannerConflict("calendar_task_binding")
                choice = await self._choice(session, identity)
                if choice.connection_id != conn.id:
                    raise PlannerConflict("calendar_choice_changed")
            elif cmd.payload.get("canonical_task_id") != task_event.task_id or conn.id != task_event.connection_id:
                raise PlannerConflict("calendar_task_binding")
            row, source = await self._event(session, cmd.payload["event_id"], conn)
            if row.version != cmd.payload["version"] or row.state in {"unknown", "deleted"}:
                raise PlannerConflict("calendar_stale_preview")
            task = (
                None if row.task_id is None else await planner_service._task(session, row.task_id, identity, lock=True)
            )
            if task_event is not None:
                if task is not None or task_event.expected_version != cmd.payload["task_version"]:
                    raise PlannerConflict("calendar_task_binding")
            elif (None if task is None else task.version) != cmd.payload["task_version"]:
                raise PlannerConflict("calendar_stale_task")
            value = json.loads(row.proposal_encrypted) if row.proposal_encrypted else None
            if (digest(value) if value else None) != cmd.payload["event_hash"]:
                raise PlannerConflict("calendar_stale_payload")
            if task_event is None:
                try:
                    adapter = await self._adapter(session, conn, identity)
                except ReauthRequired:
                    conn.state = "reauth"
                    return {"state": "reauth", "command_id": cmd.id}
            operation, external_id, etag = cmd.payload["operation"], source.external_id, cmd.payload["etag"]
            if changing:
                if operation != task_event.change or row.id != task_event.event_id or row.state != "synced":
                    raise PlannerConflict("calendar_task_binding")
            elif operation not in {"upsert", "delete", "resolve_local", "resolve_remote"}:
                raise CommandDenied("calendar_operation_invalid")
            event_id, connection_id = row.id, conn.id
            desired = EventInput.model_validate(value) if value else None
            cmd.state, cmd.claimed_at = "claimed", now
            row.state = "unknown"
            targets = list(
                (
                    await session.scalars(
                        select(BusinessCommandTarget).where(
                            BusinessCommandTarget.tenant_id == identity[0], BusinessCommandTarget.command_id == cmd.id
                        )
                    )
                ).all()
            )
            for target in targets:
                target.state = "claimed"
        # The claim transaction above has committed. Any crash leaves a visible
        # claimed command and unknown event, blocking duplicate delivery.
        remote, error = None, None
        try:
            if operation == "resolve_remote":
                try:
                    remote = await adapter.read(external_id)
                except CalendarError as exc:
                    if exc.code != "event_missing":
                        raise
                    remote = {"deleted": True, "etag": etag, "payload": {}}
                if remote.get("etag") != etag:
                    raise PreconditionFailed()
            elif changing:
                outcome = await adapter.dispatch()
                if outcome.status == "confirmed":
                    remote = {"deleted": operation == "delete", "etag": None}
                elif outcome.code == "reauth":
                    error = "change_reauth"
                elif outcome.code == "rate_limited":
                    error = "change_limited"
                elif outcome.status in {"conflict", "rejected"}:
                    error = "change_conflict" if outcome.status == "conflict" else "change_refused"
                else:
                    error = "outcome_unconfirmed"
            elif rest_create:
                remote = await adapter.dispatch()
            elif operation == "delete":
                await adapter.delete(external_id, etag)
                remote = {"deleted": True, "etag": etag, "payload": {}}
            else:
                remote = await adapter.write(external_id, desired, etag)
        except PreconditionFailed:
            error = "calendar_conflict"
            try:
                remote = await adapter.read(external_id)
            except CalendarError:
                remote = {"external_id": external_id, "etag": etag, "source_unavailable": True}
        except ChangeRevoked:
            error = "change_refused"
        except WriteRefused:
            error = "write_refused" if task_event is not None else "reauth"
        except ReauthRequired:
            error = "reauth"
        except (CalendarError, TimeoutError, OSError):
            error = "outcome_unconfirmed"
        async with async_session_maker() as session, session.begin():
            # Serialize receipt writes with sync/planner operations without
            # requiring an actor who may have been revoked after dispatch.
            await session.scalar(select(Tenant.id).where(Tenant.id == identity[0]).with_for_update())
            # Receipt persistence must survive actor revocation after dispatch.
            cmd = await session.scalar(
                select(BusinessCommand)
                .where(BusinessCommand.tenant_id == identity[0], BusinessCommand.id == command_id)
                .with_for_update()
            )
            conn = await session.scalar(
                select(WorkspaceConnection)
                .where(WorkspaceConnection.tenant_id == identity[0], WorkspaceConnection.id == connection_id)
                .with_for_update()
            )
            row, source = await self._event(session, event_id, conn)
            targets = list(
                (
                    await session.scalars(
                        select(BusinessCommandTarget).where(
                            BusinessCommandTarget.tenant_id == identity[0], BusinessCommandTarget.command_id == cmd.id
                        )
                    )
                ).all()
            )
            receipt = None
            if changing:
                if source.external_id != external_id or row.state != "unknown" or row.version != cmd.payload["version"]:
                    error = "calendar_receipt_conflict"
                elif not error:
                    receipt = external_id
            if rest_create and error is None:
                receipt = remote["external_id"]
                if not await self._bind_rest_receipt(session, row, source, receipt):
                    error = "calendar_receipt_conflict"
                else:
                    remote["etag"] = row.etag
            cmd.executed_at, cmd.error_code = datetime.now(timezone.utc), error
            if changing and error in {"change_refused", "change_conflict", "change_reauth", "change_limited"}:
                if error == "change_reauth" and conn.is_active and conn.state == "verified":
                    secret = await session.get(WorkspaceConnectionSecret, conn.id, with_for_update=True)
                    if secret and secret.secret_encrypted and digest(secret.secret_encrypted) == dispatch_grant:
                        conn.state = "reauth"
                # No mutation was confirmed. Preserve the receipt and require a new snapshot.
                cmd.state = "failed"
                row.state = "synced"
                row.version += 1
            elif error == "write_refused" and not changing:
                # This new external ID was never created. Keep the failed command and targets,
                # release only its provisional source, event and task link in this transaction.
                cmd.state = "failed"
                if not rest_create:
                    conn.state = "reauth"
                elif conn.is_active and conn.state == "verified" and conn.owner_user_id == identity[1]:
                    # A reconnect or disconnect can complete while the POST is in flight.
                    # A late refusal applies only to the grant used for this dispatch.
                    secret = await session.get(WorkspaceConnectionSecret, conn.id, with_for_update=True)
                    if secret and secret.secret_encrypted and digest(secret.secret_encrypted) == dispatch_grant:
                        conn.state = "reauth"
                await session.delete(source)
            elif error == "calendar_conflict":
                cmd.state = "failed"
                self._conflict(row, remote)
            elif error:
                cmd.state = "unknown"
                row.state = "unknown"
                cmd.reconcile_hint = (
                    "Check the selected Yandex calendar manually. Never resend or infer identity from a title."
                    if rest_create
                    else "Read provider event by the bound identity; never resend this command."
                )
                if error == "reauth":
                    conn.state = "reauth"
            else:
                cmd.state = "succeeded"
                row.state = "deleted" if remote.get("deleted") else "synced"
                concurrent_local_change = False
                if task is not None:
                    # Preserve external recurrence authority even for non-recurring
                    # events; future schedule changes must go to this source.
                    task = await session.scalar(
                        select(type(task))
                        .where(type(task).tenant_id == identity[0], type(task).id == task.id)
                        .with_for_update()
                    )
                    if task is not None:
                        task.recurrence_source = "calendar"
                        concurrent_local_change = task.version != cmd.payload["task_version"]
                        if concurrent_local_change:
                            self._conflict(row, remote, task)
                        else:
                            row.task_version = task.version
                if not concurrent_local_change:
                    row.etag, row.conflict_encrypted, row.proposal_encrypted = remote.get("etag"), None, None
                row.version += 1
                await self._audit(session, row, identity, "event_delete" if operation == "delete" else "event_update")
            for target in targets:
                target.state, target.error_code = cmd.state, error
                target.executed_at = cmd.executed_at
                target.provider_receipt = receipt if rest_create or changing else (None if error else str(row.id))
            return {"state": cmd.state, "command_id": cmd.id, "event_id": row.id, "error_code": error}


calendar_service = CalendarService()


async def authoritative_task_projection(task, projection, session, identity):
    """Read-time schedule for a linked task; no stale local fallback on failure."""
    if task.recurrence_source != "calendar":
        return projection
    source = await session.scalar(
        select(SourceObject)
        .join(CalendarEvent, CalendarEvent.source_object_id == SourceObject.id)
        .where(
            SourceObject.tenant_id == identity[0],
            CalendarEvent.tenant_id == identity[0],
            CalendarEvent.task_id == task.id,
            CalendarEvent.state != "deleted",
        )
    )
    if source is None:
        raise PlannerConflict("planner_source_unavailable")
    try:
        conn = await calendar_service._connection(session, source.connection_id, identity)
        adapter = await calendar_service._adapter(session, conn, identity)
        remote = await adapter.read(source.external_id)
        if remote.get("deleted"):
            raise CalendarError()
        if conn.provider_id == "google_calendar":
            payload = remote["payload"]
            start = payload["start"]
            recurrence = payload.get("recurrence", [])
            values = {
                "due_at": datetime.fromisoformat(start["dateTime"]) if "dateTime" in start else None,
                "due_date": date.fromisoformat(start["date"]) if "date" in start else None,
                "timezone": start.get("timeZone", "UTC"),
                "recurrence": next((line[6:] for line in recurrence if line.startswith("RRULE:")), None),
            }
        else:
            from app.integrations.calendar.caldav import validate_ical

            resource = validate_ical(remote["payload"]["icalendar"])
            event = next(e for e in resource.walk("VEVENT") if not e.get("RECURRENCE-ID"))
            start = event.decoded("DTSTART")
            values = {
                "due_at": start if isinstance(start, datetime) else None,
                "due_date": None if isinstance(start, datetime) else start,
                "timezone": str(event["DTSTART"].params.get("TZID", "UTC")),
                "recurrence": event["RRULE"].to_ical().decode() if "RRULE" in event else None,
            }
        # TaskOut's planner recurrence parser is deliberately not called for an
        # external rule: the calendar owns the complete RFC recurrence grammar.
        return projection.model_copy(update=values)
    except (CalendarError, OAuthFlowError, ValueError, KeyError, StopIteration):
        raise PlannerConflict("planner_source_unavailable") from None
