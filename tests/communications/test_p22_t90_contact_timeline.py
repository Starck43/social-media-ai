"""Contact projection: stable keysets, explicit identities and a bounded read-only result."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from app.core.config import settings
from app.services.communications import contact_timeline as timeline
from app.services.contacts.identity import identity_index

__source_only__ = True


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.setattr(settings, "PII_INDEX_KEY", Fernet.generate_key().decode())


def test_cursor_is_bound_to_actor_tenant_contact_channel():
    anchor = (datetime(2026, 12, 10, tzinfo=timezone.utc), 101)
    scope = (3, 5, 11, "telegram")
    token = timeline.pack_cursor(scope, anchor)
    assert timeline.unpack_cursor(scope, token) == anchor
    for other in ((4, 5, 11, "telegram"), (3, 4, 11, "telegram"), (3, 5, 12, "telegram"), (3, 5, 11, None)):
        with pytest.raises(ValueError):
            timeline.unpack_cursor(other, token)
    with pytest.raises(ValueError):
        timeline.unpack_cursor(scope, "broken")


def test_cross_account_and_group_metadata_never_guess_a_contact():
    account = SimpleNamespace(provider_id="telegram", auth_method="bot_token", config={}, id=42)
    msg = SimpleNamespace(channel="telegram", direction="inbound", sender_encrypted="@alex", original_id="19:2", id=2)
    thread = SimpleNamespace(thread_key="telegram:chat:19", participants=["@alex", "19"])
    assert timeline.counterpart(msg, thread, account) == (42, "telegram_id", identity_index("telegram_id", "19"))
    thread.thread_key = "telegram:chat:-10000001234"
    msg.original_id = "-10000001234:2"
    assert timeline.counterpart(msg, thread, account) is None
    thread.thread_key = "telegram:chat:19"
    assert timeline.counterpart(msg, thread, account) is None


def test_ambiguous_mail_stays_in_its_thread():
    account = SimpleNamespace(provider_id="gmail", auth_method="app_password", config={}, id=42)
    msg = SimpleNamespace(
        channel="email", direction="inbound", sender_encrypted="A <a@example.org>", original_id="INBOX:1:1"
    )
    msg.recipient_encrypted = "me@example.org"
    thread = SimpleNamespace(participants=["A <a@example.org>", "me@example.org"])
    assert timeline.counterpart(msg, thread, account) == (42, "email", identity_index("email", "a@example.org"))
    thread.participants.append("Someone else <extra@example.org>")
    assert timeline.counterpart(msg, thread, account) is None
    thread.participants = []
    msg.recipient_encrypted = "me@example.org, someone@example.org"
    assert timeline.counterpart(msg, thread, account) is None
    msg.recipient_encrypted = "me@example.org"
    msg.sender_encrypted = "a@example.org, b@example.org"
    assert timeline.counterpart(msg, thread, account) is None


@pytest.mark.asyncio
async def test_keyset_sql_bound_and_filtered_continuation(monkeypatch):
    from sqlalchemy.dialects import postgresql

    from app.models import Contact

    async def actor(_):
        return 2, 9

    monkeypatch.setattr(timeline, "_actor", actor)
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)

    class Window:
        async def scalar(self, query):
            sql = str(query.compile(dialect=postgresql.dialect()))
            assert "workspace_shared IS true" in sql and "NOT (EXISTS" in sql
            return 8

        async def execute(self, query):
            if query.column_descriptions[0]["entity"] is Contact:
                assert list(query.selected_columns.keys()) == ["id"]
                return SimpleNamespace(scalar_one_or_none=lambda: 8)
            sql = str(query.compile(dialect=postgresql.dialect()))
            assert "ORDER BY" in sql and "sent_at DESC" in sql and "id DESC" in sql and "LIMIT" in sql
            assert "owner_user_id =" in sql and "is_hidden IS false" in sql and "is_active IS true" in sql
            if "sent_at," in sql and "id) < (" in sql:
                return SimpleNamespace(all=lambda: [])
            # More unresolved rows than a single window: advance even if the visible page is empty.
            return SimpleNamespace(
                all=lambda: [
                    (SimpleNamespace(id=i, sent_at=now, channel="email"), None, SimpleNamespace(config=None))
                    for i in range(90, 57, -1)
                ]
            )

    window = Window()
    first = await timeline.contact_page(window, 8, limit=1)
    assert first["items"] == [] and first["next_before_id"] is None
    assert timeline.unpack_cursor((2, 9, 8, None), first["next_cursor"]) == (now, 59)
    last = await timeline.contact_page(window, 8, limit=1, cursor=first["next_cursor"])
    assert last["items"] == [] and last["next_cursor"] is None


@pytest.mark.asyncio
async def test_identity_conflict_on_unbound_record_never_groups():
    key = identity_index("telegram_id", "19")
    account = SimpleNamespace(provider_id="telegram", auth_method="bot_token", config={}, id=42)
    msg = SimpleNamespace(channel="telegram", original_id="19:2", id=2, contact_id=11)
    row = (msg, SimpleNamespace(thread_key="telegram:chat:19"), account)

    class Links:
        async def execute(self, _query):
            return SimpleNamespace(all=lambda: [(42, "telegram_id", key, 11), (None, "telegram_id", key, 17)])

    assert await timeline._linked(Links(), 3, [row]) == []
    account.config = {"history_cursor": {}}
    assert timeline.counterpart(msg, row[1], account) is None


@pytest.mark.asyncio
async def test_agent_and_web_share_scoped_projection(monkeypatch):
    from contextlib import asynccontextmanager
    from pathlib import Path

    from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, StrictUndefined

    from app.agent import toolset
    from app.agent.tools import call_tool
    from app.core import database
    from app.core.access_catalog import workspace_grants
    from app.core.permissions import permission_scope
    from app.core.tenant_context import tenant_scope
    from app.web import communications as web
    from tests.communications.test_p15_t04_inbox_unit import _FakeInboxSession, _seed_sample_inbox

    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    sample = _FakeInboxSession()
    _seed_sample_inbox(sample)
    sample.messages[0].subject_encrypted = "<private>"
    actor = SimpleNamespace(id=7, is_active=True)
    env = Environment(
        autoescape=True,
        undefined=StrictUndefined,
        loader=ChoiceLoader(
            [
                DictLoader({"web/base.html": "{% block content %}{% endblock %}"}),
                FileSystemLoader(Path(__file__).resolve().parents[2] / "app/web/templates"),
            ]
        ),
    )

    @asynccontextmanager
    async def source():
        yield sample

    def render(request, name, **values):
        return env.get_template(name).render(perms=SimpleNamespace(can=lambda *args: True), **values)

    monkeypatch.setattr(web, "async_session_maker", source)
    monkeypatch.setattr(database, "async_session_maker", source)
    monkeypatch.setattr(web, "render", render)
    toolset.communications.register_communications_tools()
    with tenant_scope(1), permission_scope(actor, member_grants=workspace_grants("owner")):
        result = await call_tool("contact_timeline", {"contact_id": 10})
        assert [row["id"] for row in result["items"]] == [1001, 1002]
        assert result["writes"] is False and sum(result["page_summary"].values()) == 2
        assert "<private>" not in repr(result) and "@" not in repr(result)
        html = await web.contact_timeline_page(None, contact_id=10)
        assert "&lt;private&gt;" in html and "История неполная" in html
        assert "gmail" in html and "Sales" in html and html.count("origin=timeline") == 1
        assert "Оригинал недоступен" in html and "<form" not in html


def test_cli_requires_explicit_tenant_and_actor(monkeypatch):
    from typer.testing import CliRunner

    from cli import _tenant
    from cli.commands.communications import app

    calls = []

    def member(tenant, user, body, *, required_permission, console):
        calls.append((tenant, user, required_permission))

    monkeypatch.setattr(_tenant, "run_as_workspace_member", member)
    assert CliRunner().invoke(app, ["contact-timeline", "10"]).exit_code != 0
    assert not calls
    assert CliRunner().invoke(app, ["contact-timeline", "10", "--tenant", "alpha", "--user", "7"]).exit_code == 0
    assert calls == [("alpha", 7, "comms.message.view")]


@pytest.mark.asyncio
async def test_personal_contact_directory_exact_identity_and_actor_cursor(monkeypatch):
    from sqlalchemy.dialects import postgresql

    actor = 11

    async def actor_scope(_):
        return 7, actor

    monkeypatch.setattr(timeline, "_actor", actor_scope)
    now = datetime(2026, 12, 29, tzinfo=timezone.utc)

    def record(cid, connection, email):
        return (
            SimpleNamespace(
                id=cid + 100,
                contact_id=cid,
                original_id="INBOX:3:1",
                channel="email",
                direction="inbound",
                sender_encrypted=f"Unverified display <{email}>",
                recipient_encrypted="me@example.invalid",
                sent_at=now,
            ),
            SimpleNamespace(participants=[email, "me@example.invalid"]),
            SimpleNamespace(
                id=connection,
                provider_id="mailru_mail",
                auth_method="app_password",
                config={},
                label=f"Own account {connection}",
            ),
        )

    one, other, two = (
        record(30, 10, "same@example.invalid"),
        record(20, 10, "extra@example.invalid"),
        record(40, 21, "same@example.invalid"),
    )
    active = True
    lost_binding = False

    class PersonalSession:
        async def scalars(self, stmt):
            sql = str(stmt.compile(dialect=postgresql.dialect()))
            assert "SELECT DISTINCT" in sql and "owner_user_id =" in sql and "is_active IS true" in sql
            assert "ORDER BY" in sql and "LIMIT" in sql
            bound = stmt.compile().params.get("contact_id_1")
            rows = self.current()
            ids = [msg.contact_id for msg, _, _ in rows if bound is None or msg.contact_id < bound]
            return SimpleNamespace(all=lambda: ids)

        def current(self):
            return [one, other] if actor == 11 and active else [two] if actor == 22 else []

        async def execute(self, stmt):
            sql = str(stmt.compile(dialect=postgresql.dialect()))
            if "witness_rank" in sql:
                assert "row_number()" in sql and "is_hidden IS false" in sql and "owner_user_id =" in sql
                contact_ids = next(v for k, v in stmt.compile().params.items() if isinstance(v, list))
                return SimpleNamespace(all=lambda: [r for r in self.current() if r[0].contact_id in contact_ids])
            assert "contact_identities" in sql
            rows = [
                (account.id, "email", identity_index("email", address), msg.contact_id)
                for msg, _, account in (one, other, two)
                if not (lost_binding and msg.contact_id == 30)
                for address in [getaddresses([msg.sender_encrypted])[0][1]]
            ]
            return SimpleNamespace(all=lambda: rows)

    from email.utils import getaddresses

    session = PersonalSession()
    first = await timeline.personal_contact_page(session, limit=1)
    assert first["items"] == [
        dict(id=30, display_name="same@example.invalid", channel="email", account_label="Own account 10")
    ]
    assert first["next_cursor"] and "Unverified display" not in repr(first)
    next_page = await timeline.personal_contact_page(session, limit=1, cursor=first["next_cursor"])
    assert next_page["items"][0]["id"] == 20 and next_page["next_cursor"] is None
    actor = 22
    second = await timeline.personal_contact_page(session, limit=1)
    assert second["items"][0]["id"] == 40 and second["items"][0]["account_label"] == "Own account 21"
    with pytest.raises(ValueError):
        await timeline.personal_contact_page(session, cursor=first["next_cursor"])
    actor, lost_binding = 11, True
    assert [item["id"] for item in (await timeline.personal_contact_page(session))["items"]] == [20]
    actor, active = 11, False
    assert await timeline.personal_contact_page(session) == {"items": [], "next_cursor": None}


@pytest.mark.asyncio
async def test_personal_directory_bounds_identity_parameters_across_filtered_batches(monkeypatch):
    from sqlalchemy.dialects.postgresql import asyncpg

    from app.types import ActionType

    async def actor_identity(session, resource):
        assert resource == "unifiedmessage"
        return 7, 11, "owner"

    def granted(action):
        assert action == ActionType.VIEW

    monkeypatch.setattr(timeline, "actor_identity", actor_identity)
    monkeypatch.setattr(timeline, "require_contact_permission", granted)
    monkeypatch.setattr(timeline, "require_message_permission", granted)
    account = SimpleNamespace(id=42, provider_id="telegram", auth_method="bot_token", config={}, label="Own account")
    # Simulate a busy legacy directory. Most peers have lost their binding.
    ids = list(range(70, 0, -1))
    verified = {(account.id, "telegram_id", identity_index("telegram_id", str(cid * 100))): cid for cid in (70, 35, 1)}
    sizes = []

    class Directory:
        async def scalars(self, stmt):
            assert "SELECT DISTINCT" in str(stmt)
            return SimpleNamespace(all=lambda: ids)

        async def execute(self, stmt):
            params = stmt.compile().params
            keys = next(value for value in params.values() if isinstance(value, list))
            if "witness_rank" in str(stmt):
                if "id < CASE" in str(stmt):
                    # All 100 messages per unbound contact were already examined.
                    assert not {70, 1}.intersection(keys)
                    assert all(cid * 100 in params.values() for cid in keys)
                    return SimpleNamespace(all=lambda: [])
                rows = []
                for cid in keys:
                    for mid in range(cid * 100 + 99, cid * 100 - 1, -1):
                        msg = SimpleNamespace(id=mid, contact_id=cid, channel="telegram", original_id=f"{mid}:1")
                        rows.append((msg, SimpleNamespace(thread_key=f"telegram:chat:{mid}"), account))
                return SimpleNamespace(all=lambda: rows)
            assert "contact_identities" in str(stmt)
            compiled = stmt.compile(dialect=asyncpg.dialect(), compile_kwargs={"render_postcompile": True})
            sizes.append(len(compiled.params))
            assert sizes[-1] <= 32767
            matches = [(*key, verified[key]) for key in keys if key in verified]
            if any(match[-1] == 35 for match in matches):
                matches.append((None, "telegram_id", identity_index("telegram_id", "3500"), 999))
            return SimpleNamespace(all=lambda: matches)

    page = await timeline.personal_contact_page(Directory())
    assert [item["id"] for item in page["items"]] == [70, 1]
    assert page["next_cursor"] is None
    assert len(sizes) > 1


def test_deep_directory_links_keep_locator_when_changing_channels():
    from pathlib import Path

    from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, StrictUndefined

    env = Environment(
        autoescape=True,
        undefined=StrictUndefined,
        loader=ChoiceLoader(
            [
                DictLoader({"web/base.html": "{% block content %}{% endblock %}"}),
                FileSystemLoader(Path(__file__).resolve().parents[2] / "app/web/templates"),
            ]
        ),
    )
    item = dict(id=7, display_name="Peer", channel="email", account_label="My account", timeline_cursor="w.locator")
    directory = env.get_template("web/_contact_directory.html").module.contact_directory
    assert '/contacts/7?cursor=w.locator"' in directory({"items": [item]}, compact=True)
    html = env.get_template("web/_contact_timeline.html").render(
        timeline={"contact_id": 7, "items": [], "next_cursor": "w.locator.older"},
        timeline_start=timeline.timeline_start("w.locator.current"),
        timeline_channel="telegram",
    )
    assert '/contacts/7?cursor=w.locator&amp;channel=email"' in html
    assert 'href="?cursor=w.locator.older&amp;channel=telegram"' in html
    assert '/contacts/7?cursor=w.locator"' in html
    assert "w.locator.current" not in html
