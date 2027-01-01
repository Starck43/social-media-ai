"""Offline browser requests against the actual Yandex Calendar routes, state and template."""

import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet
from starlette.requests import Request

from app.admin.csrf import SESSION_ID_KEY, CSRFTokenManager
from app.core.permissions import permission_scope
from app.integrations.calendar.transport import CalendarTransport
from app.integrations.oauth.service import decode_secret_bundle
from app.integrations.oauth.state import OAuthStateError
from app.models import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.calendar import CalendarChoice
from app.services.calendar import yandex_picker
from app.services.connections import provider_oauth as oauth
from app.web import settings as web

pytestmark = pytest.mark.asyncio
SETTINGS = "/settings?tab=connections#conn-ws-yandex_calendar"
SOURCES = "/web/sources#connect-yandex_calendar"
FIRST = "11111111-2222-3333-4444-555555555555"
SECOND = "019eb15f-5bb9-7a98-b605-e9a81961f7c4"
LABEL = '<script>alert("private")</script> & Team'
TOKEN = "fixture-access-token"
CODE = "fixture-authorization-code"
SESSION = "synthetic-browser-session"
BINDING = dict(tenant_id=6, actor_id=9, session_id=SESSION)


async def visible_calendar_providers(statement, actor_id):
    """Return the allowed provider rows for the synthetic web actor."""
    assert statement.get_final_froms()[0].name == "connector_providers"
    assert [column.key for column in statement.selected_columns] == ["provider_id"]
    params = statement.compile().params
    assert (params["id_1"], params["codename_1"]) == (actor_id, "superuser")
    return ("yandex_calendar",)


class Database:
    """In-memory SQL boundary for the web owner and a new connection only."""

    def __init__(self):
        self.added = []
        self.web_member = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def begin(self):
        return self

    async def scalars(self, statement):
        return await visible_calendar_providers(statement, BINDING["actor_id"])

    async def scalar(self, statement):
        table = statement.get_final_froms()[0].name
        params = statement.compile().params
        if table == "users":
            assert params["id_1"] == 9
            return 9
        if table == "tenants":
            assert params["id_1"] == 6
            return 6
        if table == "tenant_users":
            assert (params["user_id_1"], params["tenant_id_1"], params["channel_1"]) == (9, 6, "web")
            return SimpleNamespace(role_id=1) if self.web_member else None
        if table == "workspace_roles":
            return "owner"
        assert table in {"calendar_choices", "workspace_connections"}
        assert (params["tenant_id_1"], params["owner_user_id_1"]) == (6, 9)
        return None

    def add(self, row):
        assert isinstance(row, (WorkspaceConnection, WorkspaceConnectionSecret, CalendarChoice))
        self.added.append(row)

    async def flush(self):
        assert isinstance(self.added[-1], WorkspaceConnection)
        self.added[-1].id = 77

    async def get(self, model, identity):
        assert model is WorkspaceConnectionSecret and identity == 77
        return None


@pytest.fixture
def browser(monkeypatch):
    monkeypatch.setattr(oauth.settings, "PUBLIC_BASE_URL", "https://app.example.test")
    monkeypatch.setattr(oauth.settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    for kind in ("AUTH", "DISK", "DISK_WRITE", "MAIL", "CALENDAR"):
        monkeypatch.setattr(oauth.settings, f"YANDEX_{kind}_CLIENT_ID", f"fixture-{kind.lower()}")
    monkeypatch.setattr(oauth.settings, "YANDEX_CALENDAR_CLIENT_SECRET", "fixture-client-secret")
    state = SimpleNamespace(
        db=Database(),
        csrf=CSRFTokenManager("synthetic-key"),
        session={SESSION_ID_KEY: SESSION},
        calendars=[{"calendar_id": FIRST, "name": "Home"}, {"calendar_id": SECOND, "name": LABEL}],
        status=200,
        calls=[],
    )

    async def exchange(url, *, data, **kwargs):
        assert url == "https://oauth.yandex.ru/token" and data["code"] == CODE
        assert data["client_id"] == "fixture-calendar" and data["client_secret"] == "fixture-client-secret"
        state.calls.append("exchange")
        if len(state.calls) > 1 and getattr(state, "creating", False):
            return 200, {"access_token": "one-off-token", "expires_in": 7200, "scope": state.extra_scope}
        return 200, {"access_token": TOKEN, "expires_in": 7200}

    async def discover(self, method, url, *, headers, params=None, content=None):
        if method == "POST":
            assert url == "https://cloud-api.yandex.net/v1/calendar/calendars"
            assert headers["Authorization"] == "OAuth one-off-token"
            assert content == b'{"name": "My Work"}'
            state.calls.append("create")
            if state.outcome == "timeout":
                raise TimeoutError
            if state.outcome == "ok":
                state.calendars.append({"calendar_id": FIRST, "name": "My Work"})
            return httpx.Response(201, json={"calendar_id": FIRST})
        assert method == "GET" and url == "https://cloud-api.yandex.net/v1/calendar/user-calendars"
        assert headers["Authorization"] == "OAuth " + TOKEN and params == {"limit": 100}
        state.calls.append("discover")
        if state.status != 200:
            return httpx.Response(state.status, text=TOKEN)
        return httpx.Response(200, json={"items": state.calendars})

    monkeypatch.setattr(oauth, "async_session_maker", lambda: state.db)
    monkeypatch.setattr(oauth, "post_oauth_form", exchange)
    monkeypatch.setattr(CalendarTransport, "request", discover)
    with permission_scope(None):
        yield state


def request(browser, *, query=None, form=None, allowed=True):
    async def receive():
        return {"type": "http.request", "body": urlencode(form).encode(), "more_body": False}

    req = Request(
        dict(
            type="http",
            method="GET" if form is None else "POST",
            session=browser.session,
            app=SimpleNamespace(state=SimpleNamespace(csrf_manager=browser.csrf)),
            query_string=urlencode(query or {}, doseq=True).encode(),
            headers=[(b"content-type", b"application/x-www-form-urlencoded")],
        ),
        receive=receive,
    )
    req.state.tenant_id = 6
    req.state.web_user = SimpleNamespace(id=9, is_active=True)
    req.state.web_perms = SimpleNamespace(
        can=lambda model, action: allowed and (model, action) == ("plannertask", "create")
    )
    return req


async def connect(browser, *, sources=False, cancelled=False):
    start = await web.yandex_calendar_oauth_start(
        request(browser, query={"from_sources": int(sources)}, form={"_csrf": browser.csrf.generate_token()})
    )
    assert start.status_code == 303 and start.headers["location"].startswith("https://oauth.yandex.ru/authorize?")
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    query = {"state": state, **({"error": "access_denied"} if cancelled else {"code": CODE})}
    response = await web.yandex_calendar_oauth_callback(request(browser, query=query))
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "no-store" in response.headers["cache-control"]
    visible = response.body.decode() + repr(browser.session) + repr(dict(response.headers))
    assert all(value not in visible for value in (state, CODE, TOKEN, FIRST, SECOND, "fixture-client-secret"))
    return response


def assert_saved(browser, expected_id):
    row, secret, choice = browser.db.added
    assert (row.owner_user_id, row.tenant_id, row.config["calendar_id"]) == (9, 6, expected_id)
    assert row.config["read_only"] and not row.config["write_consent"]
    assert secret.connection_id == row.id and decode_secret_bundle(secret.secret_encrypted)["access_token"] == TOKEN
    assert choice.owner_user_id == 9 and choice.connection_id is None


@pytest.mark.parametrize("sources", [False, True])
async def test_one_calendar_skips_picker_and_returns_only_to_launch_surface(browser, sources):
    browser.calendars.pop()
    response = await connect(browser, sources=sources)
    assert response.status_code == 303 and response.headers["location"] == (SOURCES if sources else SETTINGS)
    assert browser.session["_flashes"][-1]["kind"] == "success"
    assert browser.calls == ["exchange", "discover"]
    assert_saved(browser, FIRST)


def dialog(browser, redirect, *, sources=False):
    from app.web.deps import templates

    assert redirect.status_code == 303 and redirect.headers["location"] == (SOURCES if sources else SETTINGS)
    assert redirect.body == b"" and "no-store" in redirect.headers["cache-control"]
    req = request(browser)
    picker = web._calendar_picker_context(req, 6, 9)
    assert picker and picker["handle"] not in redirect.headers["location"]
    return templates.TemplateResponse(
        request=req,
        name="web/_source_connect_card.html",
        context={
            **picker,
            "calendar_picker": picker,
            "source_connect": "yandex_calendar",
            "card": {"platform": "yandex_calendar", "plan_allowed": True},
            "service_state": "connected",
            "flashes": [],
            "csrf": browser.csrf.generate_token(),
            "settings_dialog": not sources,
        },
    )


async def test_rendered_picker_escapes_labels_posts_only_index_and_rejects_csrf_or_replay(browser):
    response = dialog(browser, await connect(browser, sources=True), sources=True)
    assert response.status_code == 200 and not browser.db.added
    html = response.body.decode()
    assert LABEL not in html and "&lt;script&gt;" in html and "&amp; Team" in html
    assert '<form method="post" action="/web/settings/calendar-connections/yandex/pick"' in html
    assert re.findall(r'name="choice" value="([^"]+)"', html) == ["0", "1", "cancel"]
    assert "<html" not in html and "data-connect-external" in html
    fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]+)"', html))
    assert fields.pop("create_handle") == fields["handle"]
    assert fields.keys() == {"_csrf", "handle"}
    try:
        assert browser.csrf.verify_token(fields["_csrf"])
        assert fields["handle"] not in repr(browser.session) and LABEL not in repr(browser.session)
        form = {**fields, "choice": "1"}
        for malformed in ({**form, "choice": "١"}, {**form, "calendar_id": SECOND}, [*form.items(), ("choice", "0")]):
            assert (await web.yandex_calendar_pick(request(browser, form=malformed))).status_code == 400
        assert (await web.yandex_calendar_pick(request(browser, form={**form, "_csrf": "wrong"}))).status_code == 403
        assert (await web.yandex_calendar_pick(request(browser, form=form, allowed=False))).status_code == 403
        assert not browser.db.added
        saved = await web.yandex_calendar_pick(request(browser, form=form))
        assert saved.status_code == 303 and saved.headers["location"] == SOURCES
        assert browser.session["_flashes"][-1]["kind"] == "success"
        replay = await web.yandex_calendar_pick(request(browser, form=form))
        assert replay.status_code == 303 and replay.headers["location"] == SETTINGS
        assert browser.session["_flashes"][-1]["kind"] == "error"
        assert_saved(browser, SECOND)
        assert browser.calls == ["exchange", "discover"]
    finally:
        yandex_picker.discard(fields["handle"])


async def test_picker_binding_is_single_use_and_expiry_does_not_depend_on_timer_delivery(monkeypatch):
    now = 100
    monkeypatch.setattr(yandex_picker, "monotonic", lambda: now)
    grant = yandex_picker.CalendarGrant(
        **BINDING,
        client_id="fixture-calendar",
        encrypted_bundle="synthetic-bundle",
        calendars=((FIRST, "Home"), (SECOND, LABEL)),
    )
    assert all(secret not in repr(grant) for secret in (SESSION, FIRST, LABEL, grant.encrypted_bundle))
    handle = yandex_picker.offer(grant)
    try:
        for change in ({"tenant_id": 7}, {"actor_id": 10}, {"session_id": "other"}):
            with pytest.raises(OAuthStateError):
                yandex_picker.consume(handle, **{**BINDING, **change})
        assert yandex_picker.consume(handle, **BINDING) is grant
        with pytest.raises(OAuthStateError):
            yandex_picker.consume(handle, **BINDING)
        handle = yandex_picker.offer(grant)
        now += yandex_picker.DEFAULT_STATE_TTL_SECONDS
        with pytest.raises(OAuthStateError):
            yandex_picker.consume(handle, **BINDING)
    finally:
        yandex_picker.discard(handle)


@pytest.mark.parametrize(
    ("choice", "kind", "notice"),
    [
        ("cancel", "info", "отменён"),
        ("9", "error", "недоступен"),
        ("1", "error", "Нет доступа"),
    ],
)
async def test_picker_cancel_out_of_range_or_web_membership_revoked(browser, choice, kind, notice):
    response = dialog(browser, await connect(browser))
    handle = response.context["handle"]
    try:
        browser.db.web_member = False
        form = {"_csrf": response.context["csrf"], "handle": handle, "choice": choice}
        result = await web.yandex_calendar_pick(request(browser, form=form))
        assert result.status_code == 303 and result.headers["location"] == SETTINGS
        flash = browser.session["_flashes"][-1]
        assert flash["kind"] == kind and notice in flash["text"]
        assert not browser.db.added
        with pytest.raises(OAuthStateError):
            yandex_picker.consume(handle, **BINDING)
    finally:
        yandex_picker.discard(handle)


@pytest.mark.parametrize(("status", "notice"), [(401, "не разрешил"), (429, "ограничил"), (503, "не вернул")])
async def test_discovery_error_is_actionable_and_does_not_expose_response(browser, status, notice):
    browser.status = status
    result = await connect(browser, sources=True)
    assert result.status_code == 303 and result.headers["location"] == SOURCES
    flash = browser.session["_flashes"][-1]
    assert flash["kind"] == "error" and notice in flash["text"]
    assert not browser.db.added


async def test_cancelled_and_malformed_callbacks_do_not_exchange_code(browser):
    response = await connect(browser, cancelled=True)
    assert response.status_code == 303 and response.headers["location"] == SETTINGS
    assert browser.session["_flashes"][-1]["kind"] == "info"
    for query in ({"state": ["first", "second"], "code": CODE}, {"state": "unknown", "code": CODE}):
        result = await web.yandex_calendar_oauth_callback(request(browser, query=query))
        assert result.status_code == 303 and result.headers["location"] == SETTINGS
        assert browser.session["_flashes"][-1]["kind"] == "error"
    assert not browser.calls and not browser.db.added


@pytest.mark.parametrize(
    ("state", "kind", "text"),
    [
        ("synced", "success", "выполнена"),
        ("reauth", "error", "повторная авторизация"),
        ("source_unavailable", "error", "Не удалось"),
    ],
)
async def test_settings_sync_reports_actual_service_result(browser, monkeypatch, state, kind, text):
    from unittest.mock import AsyncMock

    from app.services.calendar.service import calendar_service

    sync = AsyncMock(return_value={"state": state, "events": 0})
    monkeypatch.setattr(calendar_service, "sync", sync)
    req = request(browser, form={"_csrf": browser.csrf.generate_token(), "provider": "yandex_calendar"})
    req.state.web_perms.can = lambda model, action: (model, action) == ("plannertask", "update")
    response = await web.calendar_connection_sync(req, 77)
    sync.assert_awaited_once_with(77)
    assert response.status_code == 303
    flash = browser.session["_flashes"][-1]
    assert flash["kind"] == kind and text in flash["text"]


@pytest.mark.parametrize("count", [1, 2])
async def test_empty_list_can_be_rechecked_without_a_second_oauth_exchange(browser, count):
    calendars, browser.calendars = browser.calendars, []
    empty = dialog(browser, await connect(browser, sources=True), sources=True)
    assert empty.status_code == 200 and not browser.db.added
    assert "https://calendar.yandex.ru/" not in empty.body.decode()
    assert 'value="retry"' in empty.body.decode() and "Создать календарь" in empty.body.decode()
    form = {"_csrf": empty.context["csrf"], "handle": empty.context["handle"], "choice": "retry"}
    denied = await web.yandex_calendar_pick(request(browser, form={**form, "_csrf": "bad"}))
    assert denied.status_code == 403 and browser.calls == ["exchange", "discover"]
    again = dialog(browser, await web.yandex_calendar_pick(request(browser, form=form)), sources=True)
    assert again.status_code == 200 and again.context["handle"] != form["handle"]
    assert TOKEN not in again.body.decode()
    await web.yandex_calendar_pick(request(browser, form=form))
    assert browser.calls == ["exchange", "discover", "discover"] and not browser.db.added
    browser.calendars = calendars[:count]
    response = dialog(
        browser,
        await web.yandex_calendar_pick(request(browser, form={**form, "handle": again.context["handle"]})),
        sources=True,
    )
    assert response.status_code == 200 and len(response.context["labels"]) == count
    assert TOKEN not in response.body.decode() and FIRST not in response.body.decode()
    result = await web.yandex_calendar_pick(
        request(browser, form={**form, "choice": "0", "handle": response.context["handle"]})
    )
    assert result.headers["location"] == SOURCES
    assert browser.calls == ["exchange", "discover", "discover", "discover"]
    assert_saved(browser, FIRST)


async def test_empty_calendar_retry_never_extends_expiry(browser, monkeypatch):
    now = 10
    monkeypatch.setattr(yandex_picker, "monotonic", lambda: now)
    browser.calendars = []
    initial = dialog(browser, await connect(browser))
    assert initial.status_code == 200
    form = {"_csrf": initial.context["csrf"], "handle": initial.context["handle"], "choice": "retry"}
    now += yandex_picker.DEFAULT_STATE_TTL_SECONDS - 1
    again = dialog(browser, await web.yandex_calendar_pick(request(browser, form=form)))
    now += 1
    result = await web.yandex_calendar_pick(request(browser, form={**form, "handle": again.context["handle"]}))
    assert result.headers["location"] == SETTINGS and not browser.db.added
    assert browser.calls == ["exchange", "discover", "discover"]


@pytest.mark.parametrize("case", ["membership", "client", "nonempty"])
async def test_retry_requires_current_empty_grant_and_membership(browser, monkeypatch, case):
    if case != "nonempty":
        browser.calendars = []
    initial = dialog(browser, await connect(browser))
    if case == "membership":
        browser.db.web_member = False
    if case == "client":
        monkeypatch.setattr(oauth.settings, "YANDEX_CALENDAR_CLIENT_ID", "rotated")
    form = {"_csrf": initial.context["csrf"], "handle": initial.context["handle"], "choice": "retry"}
    result = await web.yandex_calendar_pick(request(browser, form=form))
    assert result.status_code == 303 and result.headers["location"] == SETTINGS
    assert browser.session["_flashes"][-1]["kind"] == "error"
    assert not browser.db.added and browser.calls == ["exchange", "discover"]


async def test_renewal_does_not_offer_another_calendar_or_an_empty_picker(browser):
    with pytest.raises(oauth.ProviderOAuthError) as exc:
        await oauth._discover_yandex_calendars(TOKEN, write=False, renewing=True, target="unavailable")
    assert exc.value.code == "calendar_not_found" and not browser.db.added


@pytest.mark.parametrize("outcome", ["ok", "timeout", "other_account", "revoked", "wrong_scope"])
async def test_inline_create_calendar_once_with_transient_extra_consent(browser, outcome):
    browser.calendars = []
    initial = dialog(browser, await connect(browser))
    assert "data-connect-navigate" in initial.body.decode() and 'name="name"' not in initial.body.decode()
    form = {"_csrf": initial.context["csrf"], "create_handle": initial.context["handle"]}
    browser.creating = True
    browser.outcome = outcome
    browser.extra_scope = "calendar:calendars.write" if outcome != "wrong_scope" else "calendar:events.write"
    start = await web.yandex_calendar_oauth_start(request(browser, form=form))
    params = parse_qs(urlsplit(start.headers["location"]).query)
    assert params["scope"] == ["calendar:calendars.write"] and form["create_handle"] not in start.headers["location"]
    callback = await web.yandex_calendar_oauth_callback(
        request(browser, query={"state": params["state"][0], "code": CODE})
    )
    assert browser.calls == ["exchange", "discover", "exchange"] and not browser.db.added
    if outcome == "wrong_scope":
        assert browser.session["_flashes"][-1]["kind"] == "error"
        yandex_picker.discard(initial.context["handle"])
        return
    create = dialog(browser, callback)
    assert 'name="name"' in create.body.decode() and "one-off-token" not in create.body.decode()
    assert create.context["handle"] != initial.context["handle"]
    fields = {
        "_csrf": create.context["csrf"],
        "choice": "create",
        "name": "My Work",
        "handle": create.context["handle"],
    }
    assert (await web.yandex_calendar_pick(request(browser, form={**fields, "_csrf": "bad"}))).status_code == 403
    browser.db.web_member = outcome != "revoked"
    saved = await web.yandex_calendar_pick(request(browser, form=fields))
    assert saved.status_code == 303 and saved.headers["location"] == SETTINGS
    assert web._calendar_picker_context(request(browser), 6, 9) is None
    if outcome == "ok":
        assert_saved(browser, FIRST)
        bundle = decode_secret_bundle(browser.db.added[1].secret_encrypted)
        assert bundle["scope"] == oauth.YANDEX_CALENDAR_SCOPE and "one-off-token" not in repr(bundle)
    else:
        assert not browser.db.added and browser.session["_flashes"][-1]["kind"] == "error"
    await web.yandex_calendar_pick(request(browser, form=fields))
    assert browser.calls.count("create") == (0 if outcome == "revoked" else 1)


async def test_disconnect_all_requires_delete_csrf_and_exact_revision_form(browser, monkeypatch):
    from app.services.calendar.service import calendar_service

    received = []

    async def disconnect(revision):
        received.append(revision)

    monkeypatch.setattr(calendar_service, "disconnect_yandex", disconnect)
    form = {"_csrf": browser.csrf.generate_token(), "revision": "a" * 64}
    denied = await web.yandex_calendar_disconnect_all(request(browser, form=form))
    assert denied.status_code == 403
    for fields, status in [
        ({**form, "revision": ""}, 400),
        ({**form, "owner_user_id": "1"}, 400),
        ({**form, "_csrf": "invalid"}, 403),
        (form, 303),
    ]:
        req = request(browser, form=fields)
        req.state.web_perms.can = lambda model, action: (model, action) == ("plannertask", "delete")
        response = await web.yandex_calendar_disconnect_all(req)
        assert response.status_code == status
        if status != 303:
            assert not received
    assert received == [form["revision"]]
    assert response.headers["location"].endswith(SETTINGS) and "no-store" in response.headers["cache-control"]


async def test_google_disconnect_all_is_separate_from_yandex(browser, monkeypatch):
    from app.services.calendar.service import calendar_service

    received = []

    async def disconnect(provider, revision):
        received.append((provider, revision))

    monkeypatch.setattr(calendar_service, "disconnect_provider", disconnect)
    form = {"_csrf": browser.csrf.generate_token(), "revision": "b" * 64}
    req = request(browser, form=form)
    assert (await web.google_calendar_disconnect_all(req)).status_code == 403
    assert not received
    req = request(browser, form=form)
    req.state.web_perms.can = lambda model, action: (model, action) == ("plannertask", "delete")
    result = await web.google_calendar_disconnect_all(req)
    assert result.status_code == 303 and result.headers["location"].endswith("#conn-ws-google_calendar")
    assert received == [("google_calendar", form["revision"])]
