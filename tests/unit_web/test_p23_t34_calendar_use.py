"""Synthetic task execution through the selected calendar, with no external account or DB."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.calendar.transport import YANDEX_CALENDAR_API
from app.integrations.calendar.yandex_rest import YandexRestCalendar
from app.models import Task, Tenant, TenantUser, User, WorkspaceConnection, WorkspaceRole
from app.models.calendar import CalendarChoice
from app.services.calendar.service import calendar_service
from app.services.execution_plan_contracts import parse_execution_plan
from app.services.task_run_operations import OPERATIONS
from app.types import ActionType
from app.web.task_surface import _calendar_connectors

__source_only__ = True

CALENDAR = "3ad51aa5-c533-422c-a704-cacbaeb080b1"
EVENT = "49ad3454-7a62-47ca-88e9-e1000dcdfc50"


class CalendarSession:
    """The SQL boundary exposes one membership, no planner deadlines and one selected connection."""

    def __init__(self):
        self.choice = NS(connection_id=73)
        self.conn = NS(
            id=73,
            provider_id="yandex_calendar",
            auth_method="oauth2",
            state="verified",
            is_active=True,
            config={"calendar_id": CALENDAR, "calendar_api": "rest", "read_only": True},
        )
        self.lookups = []

    async def scalar(self, query):
        model = query.column_descriptions[0]["entity"]
        self.lookups.append(model)
        if model in (CalendarChoice, WorkspaceConnection):
            sql = str(query)
            assert "owner_user_id" in sql and "tenant_id" in sql
            params = list(query.compile().params.values())
            assert 17 in params and 42 in params
            if model is WorkspaceConnection:
                assert self.choice.connection_id in params
                return self.conn
            return self.choice
        return {User: 17, Tenant: 42, TenantUser: NS(role_id=5), WorkspaceRole: "owner"}[model]

    async def scalars(self, query):
        from app.models import ConnectorProvider

        if query.column_descriptions[0]["entity"] is ConnectorProvider:
            assert 17 in query.compile().params.values()
            return ["yandex_calendar"]
        assert query.column_descriptions[0]["entity"] is Task
        return NS(all=lambda: [])


async def execute(session, *, actor=17, tenant=42, grants=None, **parameters):
    plan = parse_execution_plan(
        json.dumps(
            {
                "steps": [{"name": "work", "operation": "planner.read_calendar", "parameters": parameters}],
                "trigger": {"type": "once"},
            }
        )
    )
    step = plan.steps[0]
    context = NS(tenant_id=tenant, principal_id=actor, effective_at=datetime(2026, 3, 2, 16, tzinfo=timezone.utc))
    with tenant_scope(42), permission_scope(NS(id=17, is_active=True), is_owner=grants is None, member_grants=grants):
        return await OPERATIONS[step.operation](session, context, step, {}, ())


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_calendar_run_reads_selected_occurrences_without_sharing_private_data(monkeypatch, partial):
    session = CalendarSession()
    calls = []

    async def request(method, url, *, headers, params):
        assert method == "GET" and headers["Authorization"] == "OAuth synthetic"
        calls.append(url)
        if url == YANDEX_CALENDAR_API + "/user-calendars/" + CALENDAR:
            return httpx.Response(200, json={"calendar_id": CALENDAR})
        assert url == YANDEX_CALENDAR_API + "/events"
        assert params["calendar_ids"] == CALENDAR
        assert (params["from"], params["to"]) == ("2026-03-02T00:00:00Z", "2026-03-03T00:00:00Z")
        body = {
            "calendars": [{"calendar_id": CALENDAR}],
            "event_id": EVENT,
            "summary": "Личная встреча",
            "start": {"date_time": "2026-03-02T13:00:00", "time_zone": "Europe/Moscow"},
            "end": {"date_time": "2026-03-02T14:00:00", "time_zone": "Europe/Moscow"},
        }
        items = [body] if len(calls) == 2 else []
        page = {"items": items}
        if partial:
            page["iteration_key"] = f"next{len(calls)}"
        return httpx.Response(200, json=page)

    def factory(conn):
        assert conn is session.conn
        return YandexRestCalendar("synthetic", conn.config["calendar_id"], transport=NS(request=request))

    monkeypatch.setattr(calendar_service, "adapter_factory", factory)
    result = await execute(
        session,
        scope="calendar",
        query="ВСТРЕЧА",
        window={"type": "fixed", "start": "2026-03-02", "end": "2026-03-02"},
    )
    assert len(calls) == (4 if partial else 2)
    assert result.count == 1 and result.truncated is partial and result.references[0]["truncated"] is partial
    item = result.output[0]
    assert (item["title"], item["due_at"], item["read_only"]) == ("Личная встреча", "2026-03-02T10:00:00+00:00", True)
    assert result.references[0]["source_keys"] == [item["source_key"]]
    assert item["source_key"].startswith("calendar:")
    assert all(value not in repr(result) for value in (EVENT, CALENDAR, "synthetic"))
    assert "Личная встреча" not in repr((result.references, result.coverage))


@pytest.mark.asyncio
@pytest.mark.parametrize("actor,tenant", [(99, 42), (17, 999)])
async def test_other_run_principal_is_denied_before_calendar_access(actor, tenant):
    session = CalendarSession()
    with pytest.raises(PermissionError, match="planner_scope_mismatch"):
        await execute(session, actor=actor, tenant=tenant, scope="calendar")
    assert CalendarChoice not in session.lookups


@pytest.mark.asyncio
async def test_no_personal_calendar_discovery_for_planner_only_or_without_source_grant():
    session = CalendarSession()
    await execute(session, scope="mine")
    await execute(session, scope="team")
    await execute(session, scope="calendar", status="done")
    await execute(session, scope="calendar", grants=frozenset({("plannertask", ActionType.VIEW)}))
    assert CalendarChoice not in session.lookups


@pytest.mark.asyncio
async def test_missing_choice_preserves_first_party_calendar():
    session = CalendarSession()
    session.choice = None
    result = await execute(session, scope="calendar")
    assert result.count == 0 and not result.truncated
    assert CalendarChoice in session.lookups and WorkspaceConnection not in session.lookups


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,method,availability",
    [
        ("reauth", "oauth2", "reauth_required"),
        ("verified", "app_password", "unavailable"),
        ("disabled", "oauth2", "unavailable"),
    ],
)
async def test_unavailable_ranges_never_report_complete_or_use_another_account(state, method, availability):
    session = CalendarSession()
    session.conn.state, session.conn.auth_method = state, method
    if method == "app_password":
        session.conn.config = {"calendar_id": "/calendars/owner@example.test/work/", "read_only": True}
    result = await execute(session, scope="calendar")
    assert result.count == 0 and result.truncated and result.references[0]["truncated"]
    assert result.coverage[0]["availability"] == availability


def test_calendar_launchers_distinguish_read_only_sign_in_and_confirmed_write(monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://app.example.test")
    monkeypatch.setattr(settings, "YANDEX_CALENDAR_CLIENT_ID", "calendar-only")
    monkeypatch.setattr(settings, "YANDEX_CALENDAR_CLIENT_SECRET", SecretStr("synthetic"))
    monkeypatch.setattr(settings, "GOOGLE_CALENDAR_CLIENT_ID", "")
    request = NS(state=NS(web_perms=NS(can=lambda model, action: (model, action) == ("plannertask", "create"))))
    assert _calendar_connectors(request, hidden=frozenset()) == ["yandex_calendar"]
    assert _calendar_connectors(request, hidden=frozenset(), for_write=True) == []
    assert _calendar_connectors(NS(state=NS()), hidden=frozenset()) == []
    monkeypatch.setattr(settings, "YANDEX_CALENDAR_CLIENT_ID", "")
    assert _calendar_connectors(request, hidden=frozenset()) == []


@pytest.mark.parametrize("for_write", [False, True])
def test_calendar_task_wizard_respects_each_service_policy(monkeypatch, for_write):
    from app.services.connections import provider_oauth
    from app.web import source_connect

    monkeypatch.setattr(source_connect, "google_calendar_oauth_configured", lambda: True)
    monkeypatch.setattr(provider_oauth, "yandex_calendar_oauth_configured", lambda: True)
    monkeypatch.setattr(provider_oauth, "yandex_calendar_write_enabled", lambda: True)
    request = NS(state=NS(web_perms=NS(can=lambda model, action: (model, action) == ("plannertask", "create"))))
    for hidden in (
        frozenset(),
        frozenset({"google_calendar"}),
        frozenset({"yandex_calendar"}),
        frozenset({"google_calendar", "yandex_calendar"}),
    ):
        expected = [provider for provider in ("google_calendar", "yandex_calendar") if provider not in hidden]
        assert _calendar_connectors(request, hidden=hidden, for_write=for_write) == expected
