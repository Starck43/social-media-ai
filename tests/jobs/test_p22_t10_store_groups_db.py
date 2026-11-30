"""P22-T10 on PostgreSQL: live header envelopes flow through the canonical worker into Messages.

The IMAP client is the only double: ``_read_folder`` returns the envelope rows a
mailbox would produce. Everything downstream — admission, the mailbox pin, the
read, the grouping, ``messages.store_groups`` and the result projection — is the
real code path on the task-owned schema. Message bodies never enter the path.
"""

from datetime import datetime, timezone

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
from app.services.task_run_operations import store_groups
from app.types import ActionType
from tests.jobs.test_p22_t03_execution_plan_db import _connection
from tests.shared.execution_plan_payloads import mail_plan
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

SENT_AT = datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc)
ANNA = "Anna <anna@example.invalid>"
BORIS = "Boris <boris@example.invalid>"


def _envelope(uid, sender, subject, external, in_reply_to=None):
    return (4301, uid, sender, subject, SENT_AT, external, in_reply_to)


def _provider(rows_by_login):
    """Stand in for the mailbox: return the envelope rows of the account being read."""

    def read(provider, login, password, folder, limit, criteria):
        return rows_by_login[login]

    return read


async def _dispatch(job_id):
    job = await JobManager.claim_job(job_id)
    assert job is not None
    assert (await _execute_claimed(job))["status"] == "done"


async def _second_mailbox(workspace):
    """A second verified mailbox of the same owner; returns (id, pin, login)."""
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
    async with async_session_maker() as session:
        tenant_id = workspace.tenants[0].id
        messages = (await session.scalars(select(UnifiedMessage).where(UnifiedMessage.tenant_id == tenant_id))).all()
        threads = await session.scalar(select(func.count(MessageThread.id)).where(MessageThread.tenant_id == tenant_id))
        return messages, threads


async def _publish_and_run(workspace, plan, key):
    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="Sort mail by sender"))
        await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        return await api.run_task(task.id, key)


async def test_live_envelopes_are_stored_once_grouped_and_linked(workspace, monkeypatch):
    require_isolated_schema()
    connection_id, pin = await _connection(workspace)
    rows = [
        _envelope(1, ANNA, "Quarterly report", "<m1@example.invalid>"),
        _envelope(2, ANNA, "Re: Quarterly report", "<m2@example.invalid>", "m1@example.invalid"),
        _envelope(3, BORIS, "Hello", "<m3@example.invalid>"),
    ]
    monkeypatch.setattr(task_run_operations, "_read_folder", _provider({"synthetic@example.invalid": rows}))
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")

    first = await _publish_and_run(workspace, mail_plan(connection_id, pin), "synthetic-live-mail")
    await _dispatch(first.job_id)

    with workspace.scope():
        result = await api.run_results(first.run_id)
        assert [item["kind"] for item in result["items"]] == ["message_group", "message_group"]
        groups = sorted(({message["id"] for message in item["messages"]} for item in result["items"]), key=len)
        assert [len(group) for group in groups] == [1, 2]
        assert all(
            message["url"].startswith("/app/communications?thread_id=")
            for item in result["items"]
            for message in item["messages"]
        )

    messages, threads = await _stored(workspace)
    assert len(messages) == 3 and threads == 2
    assert {message.original_id for message in messages} == {"INBOX:4301:1", "INBOX:4301:2", "INBOX:4301:3"}
    assert {message.external_message_id_hash is not None for message in messages} == {True}
    assert {message.direction for message in messages} == {"inbound"}
    assert len({message.contact_id for message in messages}) == 2

    # A second run over the same window replays the same evidence: no duplicates.
    replay = await _publish_and_run(workspace, mail_plan(connection_id, pin), "synthetic-live-mail-replay")
    await _dispatch(replay.job_id)
    messages_after, threads_after = await _stored(workspace)
    assert [message.id for message in messages_after] == [message.id for message in messages]
    assert threads_after == threads
    with workspace.scope():
        replayed = await api.run_results(replay.run_id)
        assert sorted(len(item["messages"]) for item in replayed["items"]) == [1, 2]
        assert {m["id"] for item in replayed["items"] for m in item["messages"]} == {message.id for message in messages}

    # Revoking the mailbox hides its evidence from the same results.
    async with async_session_maker() as session, session.begin():
        connection = await session.get(WorkspaceConnection, connection_id)
        connection.is_active = False
    with workspace.scope():
        hidden = await api.run_results(replay.run_id)
        assert hidden["items"] == []


async def test_equal_display_names_in_two_accounts_stay_separate(workspace, monkeypatch):
    require_isolated_schema()
    first_id, first_pin = await _connection(workspace)
    second_id, second_pin = await _second_mailbox(workspace)
    monkeypatch.setattr(
        task_run_operations,
        "_read_folder",
        _provider(
            {
                "synthetic@example.invalid": [_envelope(1, "Anna <anna@first.invalid>", "One", "<a@first>")],
                "second@example.invalid": [_envelope(1, "Anna <anna@second.invalid>", "Two", "<a@second>")],
            }
        ),
    )
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")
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

    receipt = await _publish_and_run(workspace, plan, "synthetic-two-accounts")
    await _dispatch(receipt.job_id)

    messages, threads = await _stored(workspace)
    assert len(messages) == 2 and threads == 2
    assert len({message.contact_id for message in messages}) == 2
    with workspace.scope():
        result = await api.run_results(receipt.run_id)
        assert [len(item["messages"]) for item in result["items"]] == [1, 1]


async def test_verified_identity_unifies_one_sender_across_accounts(workspace, monkeypatch):
    require_isolated_schema()
    first_id, first_pin = await _connection(workspace)
    second_id, second_pin = await _second_mailbox(workspace)
    contact_id = await _verified_contact(workspace, "anna@example.invalid", [first_id, second_id])
    monkeypatch.setattr(
        task_run_operations,
        "_read_folder",
        _provider(
            {
                "synthetic@example.invalid": [_envelope(1, ANNA, "From the first account", "<v1@x>")],
                "second@example.invalid": [_envelope(7, ANNA, "From the second account", "<v2@x>")],
            }
        ),
    )
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")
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

    receipt = await _publish_and_run(workspace, plan, "synthetic-verified-sender")
    await _dispatch(receipt.job_id)

    messages, _ = await _stored(workspace)
    assert {message.contact_id for message in messages} == {contact_id}
    with workspace.scope():
        result = await api.run_results(receipt.run_id)
        assert [len(item["messages"]) for item in result["items"]] == [2]


async def test_sink_rechecks_create_permission_and_skips_unresolved_senders(workspace):
    require_isolated_schema()
    connection_id, _ = await _connection(workspace)
    context = type("Ctx", (), {"effective_at": SENT_AT, "tenant_id": workspace.tenants[0].id})()
    inputs = {
        "groups": [
            [
                [
                    "digest-1",
                    [
                        [
                            connection_id,
                            "INBOX",
                            4301,
                            1,
                            "digest-1",
                            ANNA,
                            "Subject",
                            SENT_AT.isoformat(),
                            "<s1@x>",
                            None,
                        ],
                        [connection_id, "INBOX", 4301, 2, "digest-2", "", "", None, None, None],
                    ],
                ]
            ]
        ]
    }
    grants = workspace_grants("owner") - {("unifiedmessage", ActionType.CREATE)}
    with workspace.scope(grants=grants):
        async with async_session_maker() as session:
            with pytest.raises(PermissionError):
                await store_groups(session, context, None, inputs, ())

    async with async_session_maker() as session, session.begin():
        with workspace.scope():
            output = await store_groups(session, context, None, inputs, ())
    assert output.count == 1
    assert [ref["kind"] for ref in output.references] == ["message_group"]
    messages, _ = await _stored(workspace)
    assert len(messages) == 1


async def test_mailbox_without_create_grant_cannot_publish_the_sink(workspace):
    require_isolated_schema()
    from app.services.execution_plan_contracts import ExecutionPlanError

    connection_id, pin = await _connection(workspace)
    grants = workspace_grants("owner") - {("unifiedmessage", ActionType.CREATE)}
    from app.services.planner.canonical_tasks import CreateTask, task_service
    from app.services.task_execution_plans import execution_plan_service

    async with async_session_maker() as session, session.begin():
        with workspace.scope():
            task = await task_service.create(CreateTask(title="Sink without grant"))
            task_id, version = task.id, task.version
    with workspace.scope(grants=grants), tenant_scope_ctx(workspace):
        with pytest.raises(ExecutionPlanError, match="sink_unavailable"):
            await execution_plan_service.publish(
                task_id, version, __import__("json").dumps(mail_plan(connection_id, pin))
            )


def tenant_scope_ctx(workspace):
    from app.core.tenant_context import tenant_scope

    return tenant_scope(workspace.tenants[0].id)
