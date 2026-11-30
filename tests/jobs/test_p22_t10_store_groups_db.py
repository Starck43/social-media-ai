"""P22-T10 on PostgreSQL: live header envelopes flow through the canonical worker into Messages.

The IMAP client is the only double: ``_read_folder`` returns the envelope rows a
mailbox would produce, built with the real ``_envelope`` parser wherever the sender
shape matters. Everything downstream — admission, the mailbox pin, the read, the
grouping, ``messages.store_groups`` and the result projection — is the real code
path on the task-owned schema. Message bodies never enter the path.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.api.v2 import tasks as api
from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.task_resource_pins import WorkspaceAccountPin
from app.jobs.dispatcher import _execute_claimed
from app.models import Contact, ContactIdentity, UnifiedMessage, WorkspaceConnection
from app.models.communications.message import MessageThread
from app.models.integrations.connection import WorkspaceConnectionSecret
from app.models.managers.job_manager import JobManager
from app.schemas.work_tasks import PlanPublication, WorkTaskCreate
from app.services import task_run_operations
from app.services.contacts.identity import identity_index, normalized_identity
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_run_operations import _envelope, store_groups
from app.types import ActionType
from tests.jobs.test_p22_t03_execution_plan_db import _connection
from tests.shared.execution_plan_payloads import mail_plan
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

SENT_AT = datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc)
ANNA = "Anna <anna@example.invalid>"
BORIS = "Boris <boris@example.invalid>"


def _envelope_row(uid, sender, subject, external, sent_at=SENT_AT, in_reply_to=None, recipient=""):
    return (4301, uid, sender, recipient, subject, sent_at, external, in_reply_to)


def _header_row(uid, raw_header):
    """An envelope row exactly as ``_read_folder`` builds it from a fetched header."""
    return (4301, uid, *_envelope(raw_header))


def _provider(rows_by_login):
    """Stand in for the mailbox: return the envelope rows of the account being read."""

    def read(provider, login, password, folder, limit, criteria):
        return rows_by_login[login]

    return read


def _provider_by_folder(rows_by_folder):
    """Stand in for a mailbox read of one folder, e.g. INBOX and Sent of one account."""

    def read(provider, login, password, folder, limit, criteria):
        return rows_by_folder[folder]

    return read


def _coverage(connection_id, *, count, created, ambiguous=0):
    return {
        "connection_id": connection_id,
        "status": "stored",
        "count": count,
        "created": created,
        "ambiguous": ambiguous,
    }


async def _dispatch(job_id):
    job = await JobManager.claim_job(job_id)
    assert job is not None
    assert (await _execute_claimed(job))["status"] == "done"


async def _second_mailbox(workspace):
    """A second verified mailbox of the same owner; returns (id, pin)."""
    async with async_session_maker() as session, session.begin():
        connection = WorkspaceConnection(
            tenant_id=workspace.tenants[0].id,
            owner_user_id=workspace.user.id,
            platform="yandex_mail",
            provider_id="yandex_mail",
            auth_method="app_password",
            schema_version=CATALOG_VERSION,
            label="Synthetic second inbox",
            account_key="second@example.invalid",
            config={"imap_folders": ["INBOX"]},
            is_active=True,
            state="verified",
        )
        session.add(connection)
        await session.flush()
        session.add(WorkspaceConnectionSecret(connection_id=connection.id, secret_encrypted="synthetic-fixture"))
        return connection.id, WorkspaceAccountPin.from_connection(connection).digest


def _two_mailbox_plan(first_id, first_pin, second_id, second_pin):
    plan = mail_plan(first_id, first_pin)
    plan["bindings"].append(
        {
            "name": "inbox2",
            "capability": "yandex_mail.headers.read",
            "resource_id": second_id,
            "path": "INBOX",
            "workspace_account": second_pin,
        }
    )
    plan["steps"][0]["name"] = "read1"
    plan["steps"].insert(1, {**plan["steps"][0], "name": "read2", "bindings": ["inbox2"]})
    plan["steps"][2]["inputs"] = {"mail": ["read1", "read2"]}
    return plan


async def _verified_contact(workspace, email, connection_ids):
    """One contact whose email identity is verified on each given account."""
    async with async_session_maker() as session, session.begin():
        contact = Contact(tenant_id=workspace.tenants[0].id, display_name_encrypted="Verified Anna")
        session.add(contact)
        await session.flush()
        for connection_id in connection_ids:
            session.add(
                ContactIdentity(
                    tenant_id=workspace.tenants[0].id,
                    contact_id=contact.id,
                    kind="email",
                    connection_id=connection_id,
                    value_encrypted=normalized_identity("email", email),
                    blind_index=identity_index("email", email),
                    verified=True,
                )
            )
        return contact.id


async def _stored(workspace):
    """Stored messages of the workspace tenant in ``sent_at`` order, plus the thread count."""
    async with async_session_maker() as session:
        tenant_id = workspace.tenants[0].id
        messages = (
            await session.scalars(
                select(UnifiedMessage).where(UnifiedMessage.tenant_id == tenant_id).order_by(UnifiedMessage.sent_at)
            )
        ).all()
        threads = await session.scalar(select(func.count(MessageThread.id)).where(MessageThread.tenant_id == tenant_id))
        return messages, threads


async def _publish_and_run(workspace, plan, key, title="Sort mail by sender"):
    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title=title))
        await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        return await api.run_task(task.id, key)


async def test_live_envelopes_are_stored_once_in_sent_order_grouped_and_linked(workspace, monkeypatch):
    require_isolated_schema()
    connection_id, pin = await _connection(workspace)
    # The mailbox returns the newest message first; the group must still read chronologically.
    rows = [
        _envelope_row(
            2, ANNA, "Re: Quarterly report", "<m2@example.invalid>", SENT_AT + timedelta(hours=1), "m1@example.invalid"
        ),
        _envelope_row(1, ANNA, "Quarterly report", "<m1@example.invalid>"),
        _envelope_row(3, BORIS, "Hello", "<m3@example.invalid>", SENT_AT - timedelta(hours=2)),
    ]
    monkeypatch.setattr(task_run_operations, "_read_folder", _provider({"synthetic@example.invalid": rows}))
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")

    first = await _publish_and_run(workspace, mail_plan(connection_id, pin), "synthetic-live-mail")
    await _dispatch(first.job_id)

    messages, threads = await _stored(workspace)
    assert [message.original_id for message in messages] == ["INBOX:4301:3", "INBOX:4301:1", "INBOX:4301:2"]
    assert threads == 2
    assert all(message.external_message_id_hash is not None for message in messages)
    assert {message.direction for message in messages} == {"inbound"}
    assert len({message.contact_id for message in messages}) == 2
    boris_id, anna_first_id, anna_second_id = (message.id for message in messages)

    with workspace.scope():
        result = await api.run_results(first.run_id)
        # Group order follows the keyed sender sort; inside a group the messages are chronological.
        groups = _groups_by_ids(result["items"])
        assert set(groups) == {(anna_first_id, anna_second_id), (boris_id,)}
        assert groups[(anna_first_id, anna_second_id)]["messages"] == [
            {"id": anna_first_id, "url": f"/communications?thread_id={messages[1].thread_id}"},
            {"id": anna_second_id, "url": f"/communications?thread_id={messages[2].thread_id}"},
        ]
        assert groups[(boris_id,)]["messages"] == [
            {"id": boris_id, "url": f"/communications?thread_id={messages[0].thread_id}"}
        ]
        assert result["sources"] == [_coverage(connection_id, count=3, created=3)]
        receipt = await task_run_service.get_receipt(first.run_id)
        assert receipt.status == "done"
        assert receipt.result == {
            "coverage": "complete",
            "steps": {
                "read": {"status": "done", "count": 3},
                "group": {"status": "done", "count": 2},
                "save": {"status": "done", "count": 2},
            },
        }

    # A second run over the same window replays the same evidence: no duplicates, nothing created.
    replay = await _publish_and_run(workspace, mail_plan(connection_id, pin), "synthetic-live-mail-replay")
    await _dispatch(replay.job_id)
    messages_after, threads_after = await _stored(workspace)
    assert [message.id for message in messages_after] == [message.id for message in messages]
    assert threads_after == threads
    with workspace.scope():
        replayed = await api.run_results(replay.run_id)
        assert _groups_by_ids(replayed["items"]) == groups
        assert replayed["sources"] == [_coverage(connection_id, count=3, created=0)]

    # Revoking the mailbox hides its evidence from the same results.
    async with async_session_maker() as session, session.begin():
        connection = await session.get(WorkspaceConnection, connection_id)
        connection.is_active = False
    with workspace.scope():
        hidden = await api.run_results(replay.run_id)
        assert hidden["items"] == []
        assert hidden["sources"] == []


def _by_connection(sources):
    return sorted(sources, key=lambda source: source["connection_id"])


def _groups_by_ids(items):
    """Message groups keyed by their ordered message IDs; group order follows the keyed sort."""
    return {tuple(message["id"] for message in item["messages"]): item for item in items}


async def test_sent_folder_is_outbound_and_joins_its_counterpart_group(workspace, monkeypatch):
    """A sent reply is stored outbound under its recipient, not as inbound mail from the owner."""
    require_isolated_schema()
    connection_id, pin = await _connection(workspace)
    async with async_session_maker() as session, session.begin():
        connection = await session.get(WorkspaceConnection, connection_id)
        connection.config = {"imap_folders": ["INBOX", "Sent"]}
    monkeypatch.setattr(
        task_run_operations,
        "_read_folder",
        _provider_by_folder(
            {
                "INBOX": [_envelope_row(1, BORIS, "Quarterly report", "<b1@example.invalid>")],
                "Sent": [
                    _envelope_row(
                        9,
                        "Synthetic Owner <synthetic@example.invalid>",
                        "Re: Quarterly report",
                        "<b2@example.invalid>",
                        SENT_AT + timedelta(hours=1),
                        "b1@example.invalid",
                        BORIS,
                    )
                ],
            }
        ),
    )
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")
    plan = mail_plan(connection_id, pin)
    plan["steps"][0]["name"] = "read1"
    plan["bindings"].append({**plan["bindings"][0], "name": "sent", "path": "Sent"})
    plan["steps"].insert(1, {**plan["steps"][0], "name": "read2", "bindings": ["sent"]})
    plan["steps"][2]["inputs"] = {"mail": ["read1", "read2"]}

    receipt = await _publish_and_run(workspace, plan, "synthetic-sent-folder")
    await _dispatch(receipt.job_id)

    messages, threads = await _stored(workspace)
    inbound, outbound = messages
    assert threads == 1
    assert (inbound.direction, outbound.direction) == ("inbound", "outbound")
    assert inbound.sender_encrypted == BORIS and inbound.recipient_encrypted is None
    assert outbound.sender_encrypted == "Synthetic Owner <synthetic@example.invalid>"
    assert outbound.recipient_encrypted == BORIS
    assert outbound.is_read is True
    assert inbound.contact_id == outbound.contact_id is not None
    with workspace.scope():
        result = await api.run_results(receipt.run_id)
        assert list(_groups_by_ids(result["items"])) == [(inbound.id, outbound.id)]
        assert result["sources"] == [_coverage(connection_id, count=2, created=2)]


async def test_successful_empty_mailbox_reports_zero_coverage(workspace, monkeypatch):
    """A mailbox read with no envelopes is a successful source, not a missing one."""
    require_isolated_schema()
    connection_id, pin = await _connection(workspace)
    monkeypatch.setattr(task_run_operations, "_read_folder", _provider({"synthetic@example.invalid": []}))
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")

    receipt = await _publish_and_run(workspace, mail_plan(connection_id, pin), "synthetic-empty-mailbox")
    await _dispatch(receipt.job_id)

    messages, threads = await _stored(workspace)
    assert messages == [] and threads == 0
    with workspace.scope():
        result = await api.run_results(receipt.run_id)
        assert result["items"] == []
        assert result["sources"] == [_coverage(connection_id, count=0, created=0)]
        current = await task_run_service.get_receipt(receipt.run_id)
        assert current.status == "done"
        assert current.result == {
            "coverage": "complete",
            "steps": {
                "read": {"status": "done", "count": 0},
                "group": {"status": "done", "count": 0},
                "save": {"status": "done", "count": 0},
            },
        }


async def test_failed_read_is_unavailable_not_an_empty_source(workspace, monkeypatch):
    """A read that failed under ``continue_partial`` must not look like a successful empty read."""
    require_isolated_schema()
    first_id, first_pin = await _connection(workspace)
    second_id, second_pin = await _second_mailbox(workspace)

    def read(provider, login, password, folder, limit, criteria):
        if login == "synthetic@example.invalid":
            raise OSError("synthetic mailbox failure")
        return [_envelope_row(1, ANNA, "Still readable", "<f1@example.invalid>")]

    monkeypatch.setattr(task_run_operations, "_read_folder", read)
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")
    plan = _two_mailbox_plan(first_id, first_pin, second_id, second_pin)
    plan["steps"][0]["on_failure"] = "continue_partial"

    receipt = await _publish_and_run(workspace, plan, "synthetic-partial-coverage")
    await _dispatch(receipt.job_id)

    messages, _ = await _stored(workspace)
    assert [message.original_id for message in messages] == ["INBOX:4301:1"]
    with workspace.scope():
        result = await api.run_results(receipt.run_id)
        assert _by_connection(result["sources"]) == [
            {"connection_id": first_id, "count": 0, "status": "unavailable"},
            _coverage(second_id, count=1, created=1),
        ]
        current = await task_run_service.get_receipt(receipt.run_id)
        assert current.status == "done"
        assert current.result["coverage"] == "partial"
        assert current.result["steps"]["read1"] == {"status": "unavailable"}
        assert current.result["steps"]["save"] == {"status": "done", "count": 1}


async def test_unresolved_senders_are_kept_apart_and_counted(workspace, monkeypatch):
    """A multi-address or missing ``From`` is stored without a sender, as its own visible group."""
    require_isolated_schema()
    connection_id, pin = await _connection(workspace)
    rows = [
        _header_row(
            1, b"From: Boris <boris@example.invalid>\r\nSubject: Hi\r\nDate: Thu, 26 Nov 2026 12:00:00 +0300\r\n"
        ),
        _header_row(
            2,
            b"From: a@example.invalid, b@example.invalid\r\nSubject: Two senders\r\n"
            b"Date: Thu, 26 Nov 2026 12:01:00 +0300\r\n",
        ),
        _header_row(
            3,
            b"Subject: No sender at all\r\nDate: Thu, 26 Nov 2026 12:02:00 +0300\r\n",
        ),
    ]
    assert [row[2] for row in rows] == [BORIS, "", ""]
    monkeypatch.setattr(task_run_operations, "_read_folder", _provider({"synthetic@example.invalid": rows}))
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")

    receipt = await _publish_and_run(workspace, mail_plan(connection_id, pin), "synthetic-unresolved")
    await _dispatch(receipt.job_id)

    messages, threads = await _stored(workspace)
    assert len(messages) == 3 and threads == 3
    unresolved = [message for message in messages if message.sender_encrypted is None]
    assert len(unresolved) == 2 and all(message.contact_id is None for message in unresolved)
    with workspace.scope():
        result = await api.run_results(receipt.run_id)
        assert [len(item["messages"]) for item in result["items"]] == [1, 1, 1]
        assert all(
            message["url"].startswith("/communications?thread_id=")
            for item in result["items"]
            for message in item["messages"]
        )
        assert {message["id"] for item in result["items"] for message in item["messages"]} == {
            message.id for message in messages
        }
        assert result["sources"] == [_coverage(connection_id, count=3, created=3, ambiguous=2)]


async def test_overlapping_reads_do_not_repeat_messages(workspace, monkeypatch):
    """The same mailbox read by two steps is one evidence set: no message appears twice."""
    require_isolated_schema()
    connection_id, pin = await _connection(workspace)
    rows = [
        _envelope_row(1, ANNA, "Quarterly report", "<m1@example.invalid>"),
        _envelope_row(2, ANNA, "Re: Quarterly report", "<m2@example.invalid>", SENT_AT + timedelta(hours=1)),
        _envelope_row(3, BORIS, "Hello", "<m3@example.invalid>"),
    ]
    monkeypatch.setattr(task_run_operations, "_read_folder", _provider({"synthetic@example.invalid": rows}))
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")
    plan = mail_plan(connection_id, pin)
    plan["steps"][0]["name"] = "read1"
    plan["steps"].insert(1, {**plan["steps"][0], "name": "read2"})
    plan["steps"][2]["inputs"] = {"mail": ["read1", "read2"]}

    receipt = await _publish_and_run(workspace, plan, "synthetic-overlap")
    await _dispatch(receipt.job_id)

    messages, _ = await _stored(workspace)
    assert len(messages) == 3
    with workspace.scope():
        result = await api.run_results(receipt.run_id)
        listed = [message["id"] for item in result["items"] for message in item["messages"]]
        assert sorted(listed) == sorted(message.id for message in messages) and len(listed) == 3
        assert result["sources"] == [_coverage(connection_id, count=3, created=3)]


async def test_equal_display_names_in_two_accounts_stay_separate(workspace, monkeypatch):
    require_isolated_schema()
    first_id, first_pin = await _connection(workspace)
    second_id, second_pin = await _second_mailbox(workspace)
    monkeypatch.setattr(
        task_run_operations,
        "_read_folder",
        _provider(
            {
                "synthetic@example.invalid": [_envelope_row(1, "Anna <anna@first.invalid>", "One", "<a@first>")],
                "second@example.invalid": [_envelope_row(1, "Anna <anna@second.invalid>", "Two", "<a@second>")],
            }
        ),
    )
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")

    receipt = await _publish_and_run(
        workspace, _two_mailbox_plan(first_id, first_pin, second_id, second_pin), "synthetic-two-accounts"
    )
    await _dispatch(receipt.job_id)

    messages, threads = await _stored(workspace)
    assert len(messages) == 2 and threads == 2
    assert len({message.contact_id for message in messages}) == 2
    with workspace.scope():
        result = await api.run_results(receipt.run_id)
        assert [len(item["messages"]) for item in result["items"]] == [1, 1]
        assert _by_connection(result["sources"]) == [
            _coverage(first_id, count=1, created=1),
            _coverage(second_id, count=1, created=1),
        ]


async def test_verified_identity_unifies_one_sender_across_accounts_in_sent_order(workspace, monkeypatch):
    require_isolated_schema()
    first_id, first_pin = await _connection(workspace)
    second_id, second_pin = await _second_mailbox(workspace)
    contact_id = await _verified_contact(workspace, "anna@example.invalid", [first_id, second_id])
    # The second account is read after the first but holds the older message.
    monkeypatch.setattr(
        task_run_operations,
        "_read_folder",
        _provider(
            {
                "synthetic@example.invalid": [_envelope_row(1, ANNA, "Newer, first account", "<v1@x>")],
                "second@example.invalid": [
                    _envelope_row(7, ANNA, "Older, second account", "<v2@x>", SENT_AT - timedelta(days=1))
                ],
            }
        ),
    )
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")

    receipt = await _publish_and_run(
        workspace, _two_mailbox_plan(first_id, first_pin, second_id, second_pin), "synthetic-verified-sender"
    )
    await _dispatch(receipt.job_id)

    messages, _ = await _stored(workspace)
    assert {message.contact_id for message in messages} == {contact_id}
    older_id, newer_id = (message.id for message in messages)
    with workspace.scope():
        result = await api.run_results(receipt.run_id)
        assert [item["messages"] for item in result["items"]] == [
            [
                {"id": older_id, "url": f"/communications?thread_id={messages[0].thread_id}"},
                {"id": newer_id, "url": f"/communications?thread_id={messages[1].thread_id}"},
            ]
        ]


async def test_sink_rechecks_create_permission(workspace):
    require_isolated_schema()
    connection_id, _ = await _connection(workspace)
    context = type("Ctx", (), {"effective_at": SENT_AT, "tenant_id": workspace.tenants[0].id})()
    row = [
        connection_id,
        "INBOX",
        4301,
        1,
        "digest-1",
        ANNA,
        "",
        "Subject",
        SENT_AT.isoformat(),
        "<s1@x>",
        None,
        "inbound",
    ]
    inputs = {"groups": [[["digest-1", [row]]]]}
    grants = workspace_grants("owner") - {("unifiedmessage", ActionType.CREATE)}
    with workspace.scope(grants=grants):
        async with async_session_maker() as session:
            with pytest.raises(PermissionError):
                await store_groups(session, context, None, inputs, ())
    messages, _ = await _stored(workspace)
    assert messages == []


async def test_mailbox_without_create_grant_cannot_publish_the_sink(workspace):
    require_isolated_schema()
    connection_id, pin = await _connection(workspace)
    async with async_session_maker() as session, session.begin():
        with workspace.scope():
            task = await task_service.create(CreateTask(title="Sink without grant"))
            task_id, version = task.id, task.version
    grants = workspace_grants("owner") - {("unifiedmessage", ActionType.CREATE)}
    with workspace.scope(grants=grants):
        with pytest.raises(ExecutionPlanError, match="sink_unavailable"):
            await execution_plan_service.publish(task_id, version, json.dumps(mail_plan(connection_id, pin)))
