"""Owned PostgreSQL integrations for Yandex OAuth. Only provider I/O is synthetic."""

import socket
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete, select, text

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import operator_permission_scope, permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.calendar.transport import CalendarTransport
from app.integrations.mail_check import CheckResult
from app.integrations.oauth.service import decode_secret_bundle
from app.integrations.oauth.state import OAuthStateError
from app.models import ActionAuditEvent, Tenant, User, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.calendar import CalendarChoice, CalendarEvent, SourceObject
from app.models.managers.workspace_connection_manager import workspace_connections
from app.services.calendar import yandex_picker
from app.services.calendar.service import calendar_service
from app.services.connections import provider_oauth as oauth
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.utils.crypto import decrypt_secret
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

MAIL = "yandex_mail"
CALENDAR = "yandex_calendar"
ADDRESS = "shared@example.test"
WORK = "019eb15f-5bb9-7a98-b605-e9a81961f7c4"
HOME = "11111111-2222-3333-4444-555555555555"
EVENT = "123e4567-e89b-12d3-a456-426655440000"


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    require_isolated_schema()
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://app.example.test")
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    for kind in ("AUTH", "DISK", "DISK_WRITE", "MAIL", "CALENDAR"):
        monkeypatch.setattr(settings, f"YANDEX_{kind}_CLIENT_ID", f"fixture-{kind.lower()}")
        monkeypatch.setattr(settings, f"YANDEX_{kind}_CLIENT_SECRET", f"fixture-secret-{kind.lower()}")


@pytest.fixture
async def world(personal_world):
    tenants = [t.id for t in personal_world.tenants]
    users = [u.id for u in personal_world.users]
    try:
        yield personal_world
    finally:
        with tenant_scope(bypass=True), operator_permission_scope():
            async with async_session_maker() as session, session.begin():
                connections = list(
                    await session.scalars(
                        select(WorkspaceConnection.id).where(WorkspaceConnection.tenant_id.in_(tenants))
                    )
                )
                await session.execute(text("SELECT set_config('app.action_audit_retention', 'on', true)"))
                await session.execute(delete(ActionAuditEvent).where(ActionAuditEvent.tenant_id.in_(tenants)))
            for tenant_id in tenants:
                await Tenant.objects.delete_by_id(tenant_id)
            for user_id in users:
                await User.objects.delete_by_id(user_id)
            async with async_session_maker() as session:
                for model in (ActionAuditEvent, SourceObject, CalendarEvent, CalendarChoice, WorkspaceConnection):
                    assert await session.scalar(select(model.id).where(model.tenant_id.in_(tenants)).limit(1)) is None
                assert (
                    await session.scalar(
                        select(WorkspaceConnectionSecret.connection_id)
                        .where(WorkspaceConnectionSecret.connection_id.in_(connections))
                        .limit(1)
                    )
                    is None
                )
                assert await session.scalar(select(User.id).where(User.id.in_(users))) is None
                assert await session.scalar(select(Tenant.id).where(Tenant.id.in_(tenants))) is None


@contextmanager
def actor(world, user=0, tenant=0):
    with (
        tenant_scope(world.tenants[tenant].id),
        permission_scope(world.users[user], member_grants=workspace_grants("manager" if tenant else "owner")),
    ):
        yield dict(tenant_id=world.tenants[tenant].id, actor_id=world.users[user].id, session_id=f"{world.tag}-{user}")


async def callback(provider, binding, token, connection_id=None):
    kind = provider.removeprefix("yandex_")
    url = await oauth.start_provider_oauth(**binding, provider_id=provider, connection_id=connection_id)
    query = parse_qs(urlsplit(url).query)
    assert query["client_id"] == [f"fixture-{kind}"]
    assert query["scope"] == [oauth.SPECS[provider].scope]
    calls = []

    def dns(host, port):
        assert host in {"oauth.yandex.ru", "login.yandex.ru"} and port == 443
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

    def exchange(request):
        calls.append(request.url.host)
        if request.url.host == "oauth.yandex.ru":
            assert request.method == "POST" and request.url.path == "/token"
            form = parse_qs(request.content.decode())
            assert form["client_id"] == query["client_id"]
            assert form["client_secret"] == [f"fixture-secret-{kind}"]
            assert form["redirect_uri"] == query["redirect_uri"]
            return httpx.Response(200, json={"access_token": token, "expires_in": 7200})
        assert provider == MAIL and request.url.host == "login.yandex.ru"
        assert request.headers["Authorization"] == "OAuth " + token
        return httpx.Response(200, json={"default_email": ADDRESS})

    def check_mail(provider_id, address, access_token, password, method):
        assert (provider_id, address, access_token, password, method) == (MAIL, ADDRESS, token, None, "oauth2")
        calls.append("imap")
        return CheckResult("verified", "ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
        args = dict(
            **binding, state=query["state"][0], code="synthetic-code", cancelled=False, http_client=client, resolver=dns
        )
        if provider == MAIL:
            result = await oauth.complete_mail_oauth(**args, provider_id=MAIL, mail_checker=check_mail)
            assert calls == ["oauth.yandex.ru", "login.yandex.ru", "imap"]
        else:
            result = await oauth.complete_yandex_calendar_oauth(**args)
            assert calls == ["oauth.yandex.ru"]
        return result


async def secret(connection_id):
    async with async_session_maker() as session:
        return (await session.get(WorkspaceConnectionSecret, connection_id)).secret_encrypted


async def test_mail_identity_scoped_to_actor_and_method_through_matching_reconnect(world):
    with actor(world) as first:
        manual = await workspace_connections.save(
            tenant_id=first["tenant_id"],
            actor_id=first["actor_id"],
            provider_id=MAIL,
            label="Manual",
            method="app_password",
            values={"account_login": ADDRESS, "app_password": "synthetic-manual"},
        )
        original = await secret(manual["id"])
        assert decrypt_secret(original) == "synthetic-manual"
        own = (await callback(MAIL, first, "first-access"))["connection_id"]
        assert own != manual["id"]
        with pytest.raises(oauth.ProviderOAuthError, match="connection_denied"):
            await oauth.start_provider_oauth(**first, provider_id=MAIL, connection_id=manual["id"])
    with actor(world, user=1) as second:
        with pytest.raises(oauth.ProviderOAuthError, match="connection_denied"):
            await oauth.start_provider_oauth(**second, provider_id=MAIL, connection_id=own)
        other = (await callback(MAIL, second, "other-access"))["connection_id"]
        assert other not in {own, manual["id"]}
        untouched = await secret(other)
    with actor(world):
        assert (await callback(MAIL, first, "matching-access"))["connection_id"] == own
        assert (await callback(MAIL, first, "renewed-access", own))["connection_id"] == own
        bundle = decode_secret_bundle(await secret(own))
        assert (bundle["access_token"], bundle["client_id"]) == ("renewed-access", "fixture-mail")
        assert await secret(manual["id"]) == original
        async with async_session_maker() as session:
            rows = list(
                await session.scalars(
                    select(WorkspaceConnection).where(
                        WorkspaceConnection.tenant_id == first["tenant_id"],
                        WorkspaceConnection.owner_user_id == first["actor_id"],
                        WorkspaceConnection.account_key == ADDRESS,
                    )
                )
            )
            assert {(r.id, r.auth_method, r.label) for r in rows} == {
                (manual["id"], "app_password", "Manual"),
                (own, "oauth2", ADDRESS),
            }
    with actor(world, user=1):
        assert await secret(other) == untouched


async def test_rest_picker_renewal_sync_and_selected_range_are_actor_and_workspace_bound(world, monkeypatch):
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    start = today + timedelta(hours=10)
    end = start + timedelta(hours=1)
    calls = []

    async def rest(self, method, url, *, headers, params=None):
        assert method == "GET" and url.startswith("https://cloud-api.yandex.net/v1/calendar/")
        path = urlsplit(url).path
        calls.append(path)
        if path == "/v1/calendar/user-calendars":
            assert params == {"limit": 100}
            assert headers["Authorization"] in {"OAuth initial", "OAuth renewed", "OAuth separate"}
            return httpx.Response(
                200, json={"items": [{"calendar_id": HOME, "name": "Home"}, {"calendar_id": WORK, "name": "Work"}]}
            )
        assert headers["Authorization"] == "OAuth renewed"
        if path == f"/v1/calendar/user-calendars/{WORK}":
            return httpx.Response(200, json={"calendar_id": WORK})
        assert path == "/v1/calendar/events" and params["calendar_ids"] == WORK
        assert datetime.fromisoformat(params["from"]) <= start < datetime.fromisoformat(params["to"])
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "calendars": [{"calendar_id": WORK}],
                        "event_id": EVENT,
                        "summary": "Synthetic meeting",
                        "start": {"date_time": start.replace(tzinfo=None).isoformat(), "time_zone": "UTC"},
                        "end": {"date_time": end.replace(tzinfo=None).isoformat(), "time_zone": "UTC"},
                        "updated_at": today.isoformat(),
                    }
                ]
            },
        )

    monkeypatch.setattr(CalendarTransport, "request", rest)
    with actor(world) as first:
        result = await callback(CALENDAR, first, "initial")
        handle = result["picker"]
        try:
            assert result["labels"] == ["Home", "Work"]
            assert not (await calendar_service.connections())["items"]
            with pytest.raises(OAuthStateError):
                yandex_picker.consume(handle, **{**first, "actor_id": world.users[1].id})
            grant = yandex_picker.consume(handle, **first)
            with pytest.raises(OAuthStateError):
                yandex_picker.consume(handle, **first)
            created = await oauth.save_yandex_calendar(grant, 1)
        finally:
            yandex_picker.discard(handle)
        own = created["connection_id"]
        assert created["calendar_id"] == WORK and created["state"] == "verified"
        assert (await calendar_service.connections())["choice_required"]
        await calendar_service.choose(own)
        renewed = await callback(CALENDAR, first, "renewed", own)
        assert renewed == created
        assert (await calendar_service.connections())["selected_connection_id"] == own
        bundle = decode_secret_bundle(await secret(own))
        assert (bundle["client_id"], bundle["access_token"]) == ("fixture-calendar", "renewed")
        assert await calendar_service.sync(own) == {"state": "synced", "events": 1}
        async with async_session_maker() as session:
            row = await session.get(WorkspaceConnection, own)
            assert row.config["calendar_api"] == "rest" and row.config["read_only"] and not row.config["write_consent"]
            assert row.config["calendar_id"] == WORK and row.config["last_sync"]
            source = (await session.scalars(select(SourceObject).where(SourceObject.connection_id == own))).one()
            assert source.external_id == EVENT
            event = (
                await session.scalars(select(CalendarEvent).where(CalendarEvent.source_object_id == source.id))
            ).one()
            assert event.origin == "external" and event.state == "synced"
        page = await calendar_service.events_range(start=today, end=today + timedelta(days=1))
        assert page == {
            "state": "available",
            "connection_id": own,
            "complete": True,
            "items": [{"id": EVENT, "title": "Synthetic meeting", "when": start.isoformat()}],
        }
        assert calls.count("/v1/calendar/events") == 2
    before_denials = list(calls)
    for user, tenant in ((1, 0), (0, 1)):
        with actor(world, user=user, tenant=tenant) as outsider:
            with pytest.raises(oauth.ProviderOAuthError, match="connection_denied"):
                await oauth.start_provider_oauth(**outsider, provider_id=CALENDAR, connection_id=own)
            with pytest.raises(PlannerUnavailable):
                await calendar_service.choose(own)
            with pytest.raises(PlannerUnavailable):
                await calendar_service.sync(own)
            with pytest.raises(PlannerConflict, match="calendar_choice_required"):
                await calendar_service.events_range(start=today, end=today + timedelta(days=1))
            assert calls == before_denials
    with actor(world, user=1) as second:
        handle = (await callback(CALENDAR, second, "separate"))["picker"]
        try:
            other = await oauth.save_yandex_calendar(yandex_picker.consume(handle, **second), 1)
        finally:
            yandex_picker.discard(handle)
        assert other["calendar_id"] == WORK and other["connection_id"] != own
        await calendar_service.choose(other["connection_id"])
    with actor(world):
        assert (await calendar_service.connections())["selected_connection_id"] == own
        assert decode_secret_bundle(await secret(own)) == bundle


async def test_disconnect_yandex_snapshot_scoped_and_atomic(world, monkeypatch):
    from app.services.calendar.service import calendar_revision

    async def calendars(self, method, url, *, headers, params=None):
        assert method == "GET" and url.endswith("/user-calendars")
        return httpx.Response(
            200, json={"items": [{"calendar_id": HOME, "name": "A"}, {"calendar_id": WORK, "name": "B"}]}
        )

    async def connect(binding, index):
        picker = await callback(CALENDAR, binding, "initial")
        result = await oauth.save_yandex_calendar(yandex_picker.consume(picker["picker"], **binding), index)
        return result["connection_id"]

    monkeypatch.setattr(CalendarTransport, "request", calendars)
    with actor(world, user=1) as other:
        foreign = await connect(other, 0)
        foreign_secret = await secret(foreign)
    with actor(world) as own:
        first = await connect(own, 0)
        await calendar_service.choose(first)
        stale = calendar_revision(own["tenant_id"], own["actor_id"], [first])
        second = await connect(own, 1)
        revision = calendar_revision(own["tenant_id"], own["actor_id"], [second, first])
        with pytest.raises(PlannerConflict):
            await calendar_service.disconnect_yandex(stale)
        assert (await calendar_service.connections())["selected_connection_id"] == first
        assert await secret(first) and await secret(second)
    with actor(world, user=1):
        with pytest.raises(PlannerConflict):
            await calendar_service.disconnect_yandex(revision)
    with actor(world):
        await calendar_service.disconnect_yandex(revision)
        view = await calendar_service.connections()
        assert view["selected_connection_id"] is None and not view["items"]
        assert await secret(first) == await secret(second) == ""
        with pytest.raises(PlannerConflict):
            await calendar_service.disconnect_yandex(revision)
    with actor(world, user=1):
        assert await secret(foreign) == foreign_secret
        assert [i["id"] for i in (await calendar_service.connections())["items"]] == [foreign]


async def test_google_scoped_renewal_preserves_verified_grant_until_success(world, monkeypatch):
    from pydantic import SecretStr

    from app.integrations.oauth.service import OAuthFlowError, WorkspaceOAuthService
    from app.models import ConnectorProvider
    from app.services.calendar.contracts import CalendarError, CallbackInput, GoogleConnect
    from app.services.calendar.service import CalendarService, calendar_revision

    monkeypatch.setattr(settings, "GOOGLE_CALENDAR_CLIENT_ID", "fixture-google-calendar")
    monkeypatch.setattr(settings, "GOOGLE_CALENDAR_CLIENT_SECRET", SecretStr("fixture-secret"))
    async with async_session_maker() as db, db.begin():
        provider = await db.get(ConnectorProvider, "google_calendar", with_for_update=True)
        original = provider.superuser_only
        provider.superuser_only = False

    primary = "first@example.test"
    role = "owner"
    granted = ""

    def exchange(req):
        assert req.url.host == "oauth2.googleapis.com" and req.method == "POST"
        return httpx.Response(
            200,
            json=dict(
                access_token="test-access",
                refresh_token="test-refresh",
                token_type="Bearer",
                expires_in=3600,
                scope=granted,
            ),
        )

    async def calendar(self, method, url, *, headers, params, content=None):
        assert content is None
        assert method == "GET" and headers["Authorization"] == "Bearer test-access"
        if url.endswith("/calendarList/primary"):
            assert params == {"fields": "id"}
            return httpx.Response(200, json={"id": primary})
        assert url.endswith("/calendars/primary/events") and params == {"fields": "accessRole,summary", "maxResults": 1}
        return httpx.Response(200, json=dict(accessRole=role, summary="Personal"))

    monkeypatch.setattr(CalendarTransport, "request", calendar)

    def resolve(host, port):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port))]

    try:
        with actor(world) as owner:
            async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
                svc = CalendarService(oauth=WorkspaceOAuthService(http_client=client, resolver=resolve))

                async def start(cid=None, write=False):
                    nonlocal granted
                    result = await svc.connect_google(
                        GoogleConnect(
                            calendar_id="primary", connection_id=cid, read_only=not write, write_consent=write
                        )
                    )
                    query = parse_qs(urlsplit(result["authorize_url"]).query)
                    assert query["access_type"] == ["offline"] and query["prompt"] == ["consent"]
                    granted = query["scope"][0]
                    assert set(granted.split()) == {
                        "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
                        "https://www.googleapis.com/auth/calendar.events" + ("" if write else ".readonly"),
                    }
                    return result["connection_id"], CallbackInput(state=result["state"], code="fixture-code")

                cid, initial = await start()
                await svc.callback_google(initial)
                await svc.choose(cid)
                first = await secret(cid)
                assert first
                _, stale = await start(cid, True)
                _, other = await start(cid, True)
                with pytest.raises(PermissionError):
                    await svc.callback_google(stale.model_copy(update={"connection_id": cid}))
                primary = "other@example.test"
                with pytest.raises(OAuthFlowError) as exc:
                    await svc.callback_google(other)
                assert exc.value.code == "calendar_account_mismatch"
                primary = "first@example.test"
                _, limited = await start(cid, True)
                role = "reader"
                with pytest.raises(CalendarError):
                    await svc.callback_google(limited)
                role = "owner"
                _, narrower = await start(cid, True)
                granted = granted.split()[0]
                with pytest.raises(OAuthFlowError) as exc:
                    await svc.callback_google(narrower)
                assert exc.value.code == "calendar_scope_mismatch"
                assert await secret(cid) == first
                for write in (True, False):
                    _, renewal = await start(cid, write)
                    before = (await svc.connections())["items"][0]
                    assert before["state"] == "verified" and before["read_only"] is write
                    await svc.callback_google(renewal)
                    view = await svc.connections()
                    assert view["selected_connection_id"] == cid
                    after = view["items"][0]
                    assert after["read_only"] is not write and after["calendar_label"] == "Personal"
                    assert after["auth_method"] == ("oauth2" if write else "oauth2_readonly")
                async with async_session_maker() as db:
                    actions = list(
                        await db.scalars(
                            select(ActionAuditEvent.action).where(
                                ActionAuditEvent.tenant_id == owner["tenant_id"],
                                ActionAuditEvent.resource_kind == "connection",
                                ActionAuditEvent.resource_id == str(cid),
                            )
                        )
                    )
                    assert actions == ["connector.authorize"] * 3
                revision = calendar_revision(owner["tenant_id"], owner["actor_id"], [cid], "google_calendar")
                with pytest.raises(PlannerConflict):
                    await svc.disconnect_yandex(revision)
                await svc.disconnect_provider("google_calendar", revision)
                assert await secret(cid) == "" and not (await svc.connections())["items"]
    finally:
        async with async_session_maker() as db, db.begin():
            provider = await db.get(ConnectorProvider, "google_calendar", with_for_update=True)
            provider.superuser_only = original


async def test_google_dialog_calendar_selection(world, monkeypatch):
    from types import SimpleNamespace
    from urllib.parse import urlencode

    from pydantic import SecretStr
    from starlette.requests import Request

    from app.admin.csrf import SESSION_ID_KEY, CSRFTokenManager
    from app.models import ConnectorProvider
    from app.services.calendar import google_picker
    from app.web import settings as web
    from app.web import settings_oauth
    from tests.shared.settings_layout_fixtures import environment

    monkeypatch.setattr(settings, "GOOGLE_CALENDAR_CLIENT_ID", "fixture-calendar")
    monkeypatch.setattr(settings, "GOOGLE_CALENDAR_CLIENT_SECRET", SecretStr("fixture-secret"))
    csrf = CSRFTokenManager("synthetic-key")
    browser = {SESSION_ID_KEY: "browser-session"}
    label = "<script>Work</script>"
    granted = ""

    def request(form=None):
        async def receive():
            return {"type": "http.request", "body": urlencode(form).encode(), "more_body": False}

        req = Request(
            dict(
                type="http",
                method="GET" if form is None else "POST",
                session=browser,
                app=SimpleNamespace(state=SimpleNamespace(csrf_manager=csrf)),
                query_string=b"",
                headers=[(b"content-type", b"application/x-www-form-urlencoded")],
            ),
            receive=receive,
        )
        req.state.tenant_id = world.tenants[0].id
        req.state.web_user = world.users[0]
        req.state.web_perms = SimpleNamespace(can=lambda model, action: (model, action) == ("plannertask", "create"))
        return req

    async def exchange(url, data, **kwargs):
        assert url == "https://oauth2.googleapis.com/token" and data["code_verifier"]
        return 200, dict(
            access_token="fixture-access",
            refresh_token="fixture-refresh",
            expires_in=3600,
            token_type="Bearer",
            scope=granted,
        )

    async def google(self, method, url, *, headers, params, content=None):
        assert method == "GET" and content is None and headers["Authorization"] == "Bearer fixture-access"
        if url.endswith("/calendarList"):
            assert params["minAccessRole"] == "reader"
            if "pageToken" in params:
                assert params["pageToken"] == "second"
                return httpx.Response(
                    200, json={"items": [{"id": "primary@example.test", "primary": True, "summary": "Home"}]}
                )
            return httpx.Response(
                200, json={"items": [{"id": "internal-calendar", "summary": label}], "nextPageToken": "second"}
            )
        if url.endswith("/calendarList/primary"):
            return httpx.Response(200, json={"id": "primary@example.test"})
        assert url.endswith("/calendars/internal-calendar/events") and params["fields"] == "accessRole,summary"
        return httpx.Response(200, json={"accessRole": "reader", "summary": "Work"})

    monkeypatch.setattr(google_picker, "post_oauth_form", exchange)
    monkeypatch.setattr(CalendarTransport, "request", google)
    async with async_session_maker() as db, db.begin():
        provider = await db.get(ConnectorProvider, "google_calendar", with_for_update=True)
        original = provider.superuser_only
        provider.superuser_only = False

    async def choose(owner):
        nonlocal granted
        start = await web.google_calendar_start(request({"_csrf": csrf.generate_token(), "choose": "1"}))
        fields = parse_qs(urlsplit(start.headers["location"]).query)
        granted = fields["scope"][0]
        assert "calendar.events.readonly" in granted and "calendar.calendarlist.readonly" in granted
        state = fields["state"][0]
        done = await settings_oauth.oauth_callback(request(), "google_calendar", state=state, code="fixture-code")
        assert done.headers["location"].endswith("#conn-ws-google_calendar")
        args = (owner["tenant_id"], owner["actor_id"])
        assert not web._calendar_picker_context(request(), *args)
        picker = web._calendar_picker_context(request(), *args, "google_calendar")
        assert picker["labels"] == ["Home", label]
        html = (
            environment().get_template("web/_google_calendar_picker.html").render(calendar_picker=picker, csrf="csrf")
        )
        assert "&lt;script&gt;" in html
        assert all(
            x not in html + repr(browser)
            for x in ("internal-calendar", "fixture-access", "fixture-refresh", state, label)
        )
        return {"_csrf": csrf.generate_token(), "handle": picker["handle"], "choice": "1"}

    try:
        with actor(world) as owner:
            cancel = await choose(owner)
            await web.google_calendar_pick(request({**cancel, "choice": "cancel"}))
            await web.google_calendar_pick(request(cancel))
            assert not (await calendar_service.connections())["items"]
            form = await choose(owner)
            assert (await web.google_calendar_pick(request({**form, "_csrf": "invalid"}))).status_code == 403
            browser[SESSION_ID_KEY] = "other"
            await web.google_calendar_pick(request(form))
            browser[SESSION_ID_KEY] = "browser-session"
            assert not (await calendar_service.connections())["items"]
            await web.google_calendar_pick(request(form))
            view = await calendar_service.connections()
            assert view["selected_connection_id"] is None
            (row,) = view["items"]
            assert row["calendar_id"] == "internal-calendar" and row["read_only"] and row["state"] == "verified"
            assert decode_secret_bundle(await secret(row["id"]))["refresh_token"] == "fixture-refresh"
            await web.google_calendar_pick(request(form))
            await web.google_calendar_pick(request(await choose(owner)))
            assert len((await calendar_service.connections())["items"]) == 1
    finally:
        async with async_session_maker() as db, db.begin():
            provider = await db.get(ConnectorProvider, "google_calendar", with_for_update=True)
            provider.superuser_only = original
