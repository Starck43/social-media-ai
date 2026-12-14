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
    thread = SimpleNamespace(participants=["A <a@example.org>", "me@example.org"])
    assert timeline.counterpart(msg, thread, account) == (42, "email", identity_index("email", "a@example.org"))
    thread.participants.append("Someone else <extra@example.org>")
    assert timeline.counterpart(msg, thread, account) is None
    thread.participants = []
    msg.sender_encrypted = "a@example.org, b@example.org"
    assert timeline.counterpart(msg, thread, account) is None
