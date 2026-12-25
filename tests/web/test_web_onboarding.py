"""Onboarding and navigation for a workspace that starts empty (docs/platform/API.md).

The source step posts directly. Task setup links to the unified editor.
The legacy schedule form sends the browser to a fresh editor without saving.

The navigation half pins the two invariants the old template violated: sections
live as data (`app/web/nav.py`, not a tuple literal in the HTML), and the
mobile bar never contains a `#` placeholder — it has no room for a roadmap.

`tests/conftest.py` forces `is_bypass()` for every test, so reads inside the
ASGI stack see *all* workspaces: what a checklist step decides cannot be
asserted by planting rows here. The tests therefore pin the rule the page
implements — a step that is not done carries an action, a step that is done does
not — and let the create endpoints be covered by what they write to the DB.
"""

from __future__ import annotations

import re
import secrets
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.tenant_context import tenant_scope
from app.main import create_application
from app.models import Platform, Role, Source, User
from app.models.managers.tenant_manager import TenantUserManager
from app.types import PlatformRoleType, WorkspaceRoleType
from app.web.nav import MOBILE_NAV_ITEMS, NAV_ITEMS
from tests.shared.account_cleanup import purge_account  # noqa: E402
from tests.shared.legacy_schedules import schedule_rows

CSRF_RE = re.compile(r'name="_csrf" value="([^"]+)"')
DENIED = "Недостаточно прав для этого действия"
DONE = "готово"
TODO = "не сделано"
# The source form carries this hidden field; its presence is how a test tells
# "the member got the form" from "the member got the read-only note".
WIZARD_MARKER = 'name="next" value="/web/onboarding"'
# The control class as it was written out by hand, 80 times across the
# templates. One macro (`_macros.control`) owns it now; a template that spells
# it out again has reintroduced the drift that macro removed.
RAW_CONTROL_CLASS = (
    "w-full rounded-lg border border-slate-300 dark:border-slate-700 bg-white dark:bg-slate-950 px-3 py-2"
)
FORM_FIELD_RE = re.compile(r'<form[^>]*\baction="([^"]+)"[^>]*>(.*?)</form>', re.S)
FIELD_NAME_RE = re.compile(r'\bname="([^"]+)"')
LABEL_FOR_RE = re.compile(r'<label[^>]*\bfor="([^"]+)"')


def _form_fields(html: str, action: str) -> set[str]:
    """Read submitted names from the rendered wizard, including CSRF and the return path."""
    for found_action, body in FORM_FIELD_RE.findall(html):
        if found_action == action:
            return set(FIELD_NAME_RE.findall(body))
    raise AssertionError(f"no form posting to {action}")


class _Perms:
    """A member who may do everything — the wizard only hides a form."""

    def can(self, *_args, **_kwargs) -> bool:
        return True


def _render(name: str, **extra) -> str:
    """Render a page template directly, with the context its route supplies.

    Not through the ASGI stack: `conftest` forces `is_bypass()`, so a request
    sees *every* workspace's rows and the checklist may read as already done —
    the very thing these tests must be able to see unfinished. Rendering the
    template with an explicit context makes "no source yet" a fact of the test
    rather than of whatever the database happens to hold.
    """
    from app.tasks.cron import cron_to_human
    from app.types import SourceType
    from app.web.deps import templates
    from app.web.nav import MOBILE_NAV_ITEMS, NAV_ITEMS

    platforms = [SimpleNamespace(platform_type=SimpleNamespace(db_value="vk"), name="ВКонтакте")]
    from starlette.requests import Request

    application = create_application()
    request = Request(
        {
            "type": "http",
            "app": application,
            "router": application.router,
            "path": "/",
            "root_path": "",
            "headers": [],
            "scheme": "http",
            "server": ("testserver", 80),
        }
    )
    context: dict = {
        "request": request,
        "nav": NAV_ITEMS,
        "mobile_nav": MOBILE_NAV_ITEMS,
        "user": None,
        "memberships": [],
        "workspaces": [],
        "tenant": SimpleNamespace(name="WS", slug="ws", plan="free"),
        "unread_notifications": 0,
        "perms": _Perms(),
        "csrf": "test-csrf",
        "flashes": [],
        "path": "/",
        "section": "",
        # Shared by both pages under test.
        "platforms": platforms,
        "source_types": list(SourceType),
        "cron_to_human": cron_to_human,
        "modes": (("pull", "Через API платформы"),),
        "members": [],
        # The list pages.
        "is_superuser": False,
        "filter_tenant_id": None,
        "tenants": [],
        "scenarios": [],
        "sources": [],
        "is_owner": True,
        "effective_active": set(),
        # Connection state per source row, plus a banner per blocked platform.
        # Empty here: the list pages under test carry no sources.
        "source_connections": {},
        "connection_banners": [],
        "user_sources_json": [],
        # The wizard: a workspace that has neither yet.
        "has_source": False,
        "has_task": False,
    }
    context.update(extra)
    return templates.get_template(name).render(**context)


# ── navigation as data ─────────────────────────────────────────────────────


def test_every_ready_section_has_a_real_route() -> None:
    # A `#` href is a dead link; placeholders carry `ready=False` instead.
    assert all(item.href.startswith("/web/") for item in NAV_ITEMS if item.ready)
    assert all(item.href == "#" for item in NAV_ITEMS if not item.ready)


def test_mobile_bar_only_offers_reachable_sections() -> None:
    # The fixed bottom bar replaces the sidebar below `md`, so it has no room
    # for the "скоро" roadmap — a placeholder there is just a broken tap.
    assert MOBILE_NAV_ITEMS
    assert all(item.ready and item.href.startswith("/web/") for item in MOBILE_NAV_ITEMS)
    assert set(MOBILE_NAV_ITEMS) <= set(NAV_ITEMS)


def test_no_dead_links_in_the_sidebar() -> None:
    # Regression: the old template listed a section with a `#` href.
    dead = [item.label for item in NAV_ITEMS if item.ready and item.href == "#"]
    assert dead == []


def test_ready_sections_cover_the_pages_that_exist() -> None:
    keys = {item.key for item in NAV_ITEMS if item.ready}
    assert {"dashboard", "tasks", "scenarios"} <= keys


# ── the wizard, through the ASGI stack ─────────────────────────────────────


async def _client() -> AsyncClient:
    app = create_application()
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver", follow_redirects=True)


async def _csrf(client: AsyncClient, path: str) -> str:
    page = await client.get(path)
    assert page.status_code == 200, f"{path} -> {page.status_code}"
    match = CSRF_RE.search(page.text)
    assert match, f"no csrf input on {path}"
    return match.group(1)


def _name(prefix: str) -> str:
    return f"{prefix}{secrets.token_hex(4)}"


async def _register(client: AsyncClient, prefix: str) -> tuple[User, int]:
    """Sign up: the new user owns a fresh workspace (membership role `owner`)."""
    username = _name(prefix)
    token = await _csrf(client, "/register")
    resp = await client.post(
        "/register",
        data={
            "username": username,
            "email": f"{username}@example.com",
            "password": "secret-password-1",
            "workspace": f"{prefix} workspace",
            "_csrf": token,
        },
    )
    assert resp.status_code == 200
    user = await User.objects.get(username=username)
    memberships = await TenantUserManager().web_memberships(user.id)
    assert user is not None and memberships
    return user, memberships[0].tenant_id


async def _login(client: AsyncClient, username: str, password: str = "secret-password-1") -> None:
    token = await _csrf(client, "/login")
    resp = await client.post("/login", data={"username": username, "password": password, "_csrf": token})
    assert resp.status_code == 200


async def _platform_value() -> str:
    platform = await Platform.objects.filter(is_active=True).first()
    assert platform is not None, "the test database seeds platforms"
    return platform.platform_type.db_value


async def _drop(user: User | None, tenant_id: int | None) -> None:
    if user is not None:
        # Fixture accounts sponsor their workspace; purge_account follows the
        # accepted teardown order (payer consents, audit events, tenant,
        # tariff, account).
        await purge_account(user.id)


async def _invitee(prefix: str, workspace_role: WorkspaceRoleType, tenant_id: int, password: str) -> User:
    """A web user in someone else's workspace with a *non*-owner membership."""
    username = _name(prefix)
    role = await Role.objects.get(codename=PlatformRoleType.USER.value)
    assert role is not None, f"role {PlatformRoleType.USER.value} is seeded"
    user = await User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=password,
        role_id=role.id,
    )
    await TenantUserManager().add_web_member(tenant_id=tenant_id, user_id=user.id, role=workspace_role.value)
    return user


async def test_owner_gets_a_form_for_every_step_that_is_not_done() -> None:
    """A step is either `готово` (no form) or `не сделано` (form + CTA)."""
    async with await _client() as client:
        user, tenant_id = await _register(client, "OnbFresh")
        try:
            page = await client.get("/onboarding")
            assert page.status_code == 200
            assert "Начало работы" in page.text
            assert page.text.count(WIZARD_MARKER) + page.text.count(
                'href="/web/tasks/new" class="ui-button ui-button-soft mt-4"'
            ) == page.text.count(TODO)
            assert page.text.count(DONE) + page.text.count(TODO) == 2, "two steps"
        finally:
            await _drop(user, tenant_id)


@pytest.mark.parametrize("prefix", ["/web", ""])
async def test_wizard_creates_a_source_and_returns_to_the_wizard(prefix: str) -> None:
    wizard = f"{prefix}/onboarding"
    async with await _client() as client:
        user, tenant_id = await _register(client, "OnbSource")
        external_id = secrets.token_hex(6)
        source_id = None
        try:
            platform = await _platform_value()
            token = await _csrf(client, wizard)
            resp = await client.post(
                f"{prefix}/sources",
                data={
                    "name": "Wizard source",
                    "platform": platform,
                    "external_id": external_id,
                    "source_type": "user",
                    "next": wizard,
                    "_csrf": token,
                },
            )
            # It landed back on the wizard, not on the list page.
            assert resp.status_code == 200
            assert resp.url.path == wizard
            assert "добавлен" in resp.text

            with tenant_scope(bypass=True):
                source = await Source.objects.filter(external_id=external_id).first()
            assert source is not None
            source_id = source.id

            # The step reads as done for everyone the wizard is shown to: the
            # source form is gone and task creation uses the canonical editor.
            page = await client.get(wizard)
            assert DONE in page.text
            assert WIZARD_MARKER not in page.text, "the completed source step has no form"
            assert page.text.count(WIZARD_MARKER) + page.text.count(
                'href="/web/tasks/new" class="ui-button ui-button-soft mt-4"'
            ) == page.text.count(TODO)
        finally:
            if source_id is not None:
                with tenant_scope(bypass=True):
                    await Source.objects.delete(id=source_id)
            await _drop(user, tenant_id)


async def test_legacy_schedule_post_opens_editor_without_creating() -> None:
    async with await _client() as client:
        user, tenant_id = await _register(client, "OnbTask")
        name = _name("wizard-task")
        try:
            token = await _csrf(client, "/onboarding")
            resp = await client.post(
                "/tasks",
                data={
                    "name": name,
                    "job_type": "collect",
                    "cron_custom": "@once",
                    "next": "/onboarding",
                    "_csrf": token,
                },
            )
            assert resp.status_code == 200 and resp.url.path == "/web/tasks/new"
            with tenant_scope(bypass=True):
                assert await schedule_rows.filter(name=name).first() is None
        finally:
            await _drop(user, tenant_id)


async def test_read_only_member_gets_no_wizard_form_and_cannot_create() -> None:
    owner = member = None
    tenant_id = None
    external_id = secrets.token_hex(6)
    platform = await _platform_value()
    try:
        async with await _client() as c:
            owner, tenant_id = await _register(c, "OnbROwner")
            member = await _invitee("OnbRViewer", WorkspaceRoleType.VIEWER, tenant_id, "secret-password-1")

        async with await _client() as m:
            await _login(m, member.username)

            page = await m.get("/onboarding")
            assert page.status_code == 200
            assert 'href="/web/tasks/new"' not in page.text
            assert WIZARD_MARKER not in page.text, "a read-only member must not get the wizard forms"

            # The hidden form is not the check: a crafted POST is refused, and
            # nothing is written.
            token = CSRF_RE.search(page.text).group(1)
            resp = await m.post(
                "/sources",
                data={
                    "name": "Sneaky source",
                    "platform": platform,
                    "external_id": external_id,
                    "source_type": "user",
                    "next": "/onboarding",
                    "_csrf": token,
                },
            )
            assert resp.status_code == 200
            assert resp.history[0].status_code == 302
            assert resp.history[0].headers["location"] == "/onboarding"
            assert resp.url.path == "/onboarding"
            assert DENIED in resp.text
            with tenant_scope(bypass=True):
                assert await Source.objects.filter(external_id=external_id).first() is None
    finally:
        await _drop(member, tenant_id)
        await _drop(owner, tenant_id)


async def test_next_cannot_be_an_open_redirect() -> None:
    async with await _client() as client:
        user, tenant_id = await _register(client, "OnbRedir")
        external_id = secrets.token_hex(6)
        try:
            data = {
                "name": "Redirect probe",
                "platform": await _platform_value(),
                "external_id": external_id,
                "source_type": "user",
                "_csrf": await _csrf(client, "/onboarding"),
            }
            for target in (
                "https://evil.example/steal",
                "//evil.example/onboarding",
                "/web/onboarding?next=//evil.example",
                "/onboarding/extra",
                "/web/onboarding#step",
            ):
                resp = await client.post("/sources", data={**data, "next": target}, follow_redirects=False)
                assert resp.status_code == 302
                assert resp.headers["location"] == "/sources"
        finally:
            with tenant_scope(bypass=True):
                for source in await Source.objects.filter(tenant_id=tenant_id, external_id=external_id).all():
                    await Source.objects.delete(id=source.id)
            await _drop(user, tenant_id)


def test_wizard_posts_the_fields_accepted_by_source_add() -> None:
    """The source catalog now connects providers. The wizard still posts to the source handler."""
    from inspect import signature

    from fastapi.params import Form

    from app.web.sources import source_add

    wizard = _render("web/onboarding.html")
    fields = _form_fields(wizard, "/web/sources")
    assert fields == {"name", "platform", "external_id", "source_type", "_csrf", "next"}
    assert WIZARD_MARKER in wizard
    form = {
        param.default.alias or param.name: param.default
        for param in signature(source_add).parameters.values()
        if isinstance(param.default, Form)
    }
    assert fields <= form.keys()
    assert form.keys() - fields == {"tenant_id", "mode", "token_owner"}
    assert all(not form[key].is_required() for key in form.keys() - fields)


def test_wizard_labels_point_at_real_inputs() -> None:
    page = _render("web/onboarding.html")
    targets = set(LABEL_FOR_RE.findall(page))
    assert {"ob-name", "ob-platform", "ob-source_type", "ob-external_id"} <= targets
    for target in targets:
        assert page.count(f'id="{target}"') == 1, f"wizard label needs one input: {target}"


def test_form_controls_come_from_one_macro() -> None:
    """The control class is defined once, in `_macros.control`.

    It was written out by hand 80 times across the templates — which is how the
    focus ring ended up on some fields and not others. Only the macro itself
    may still spell it out.
    """
    from app.web.deps import templates

    offenders = []
    for name in ("sources.html", "task_quick_create.html", "onboarding.html"):
        source = templates.get_template(f"web/{name}").filename
        with open(source, encoding="utf-8") as fh:
            if RAW_CONTROL_CLASS in fh.read():
                offenders.append(name)
    assert offenders == [], f"control class written out by hand in {offenders}"

    # …and the macro still produces it. `_macros.html` holds only definitions,
    # so rendering it yields nothing: ask the template's module for the macro.
    macros = templates.get_template("web/_macros.html").module
    assert RAW_CONTROL_CLASS in macros.control()


# ── the dashboard welcome walkthrough ───────────────────────────────────────


def _dashboard(kpis, *, show_welcome: bool, scenarios_count: int) -> str:
    """Render the dashboard with explicit welcome state (see `_render`)."""
    return _render(
        "web/dashboard.html",
        kpis=kpis,
        analytics=SimpleNamespace(
            toxicity=SimpleNamespace(analyzed=0, toxic=0, toxic_percent=0.0),
            content_mix=[],
            top_topics=[],
            hashtags=[],
            recent=[],
        ),
        recent_tasks=[],
        effective_active=set(),
        pipeline=None,
        cron_to_human=SimpleNamespace(__call__=lambda e: ""),
        show_welcome=show_welcome,
        scenarios_count=scenarios_count,
        # `plan_badge` reads this; the route gets it from `render()`.
        plan_labels={"free": "Free"},
        # An owner: every section the dashboard points at is open.
        offer=dict.fromkeys(
            ("sources", "add_source", "add_scenario", "tasks", "add_task", "digests", "analytics"), True
        ),
    )
