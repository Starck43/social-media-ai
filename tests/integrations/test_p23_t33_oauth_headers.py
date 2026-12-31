"""Synthetic SQL and IMAP boundaries for the canonical header reader."""

import imaplib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from app.core.config import settings
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.catalog.task_capabilities import CAPABILITIES, ResourceKind
from app.integrations.email import imap_sync
from app.integrations.oauth.service import encode_secret_bundle
from app.integrations.task_resources import ResourceSelection, ScopedResource, WorkspaceAccountPin, _account_issue
from app.models import WorkspaceConnection, WorkspaceConnectionSecret
from app.services.connections import provider_oauth as oauth
from app.services.task_run_operations import read_headers
from app.services.task_run_worker import TaskRunStopped

__source_only__ = True
LOGIN = "synthetic@example.test"
TOKEN = "synthetic-imap-grant"
LEGACY_SCOPE = "login:email login:info mail:imap_ro"


@pytest.fixture
def mailbox(monkeypatch):
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    for kind in ("AUTH", "DISK", "DISK_WRITE", "MAIL", "CALENDAR"):
        monkeypatch.setattr(settings, f"YANDEX_{kind}_CLIENT_ID", f"fixture-{kind.lower()}")
    monkeypatch.setattr(settings, "YANDEX_MAIL_CLIENT_SECRET", "fixture-secret")
    return WorkspaceConnection(
        id=7,
        tenant_id=1,
        owner_user_id=2,
        platform="email",
        provider_id="yandex_mail",
        schema_version=CATALOG_VERSION,
        account_key=LOGIN,
        auth_method="oauth2",
        is_active=True,
        state="verified",
        config={
            "account_login": LOGIN,
            "imap_folders": ["Archive"],
            "imap_host": "untrusted.invalid",
            "imap_port": 143,
        },
    )


@pytest.mark.parametrize(
    "provider, method, available",
    [
        ("yandex_mail", "oauth2", True),
        ("yandex_mail", "app_password", True),
        ("mailru_mail", "oauth2", False),
        ("mailru_mail", "app_password", True),
        ("gmail", "oauth2", False),
        ("custom_mail", "oauth2", False),
        ("gmail", "app_password", True),
        ("yandex_mail", "oauth_token", False),
    ],
)
def test_catalog_and_pinned_account_agree_on_supported_mail_methods(mailbox, provider, method, available):
    mailbox.provider_id = provider
    mailbox.auth_method = method
    cap = CAPABILITIES[provider + ".headers.read"]
    pin = WorkspaceAccountPin.from_connection(mailbox)
    assert (_account_issue(mailbox, cap, pin) is None) is available
    mailbox.auth_method = "oauth2" if method == "app_password" else "app_password"
    assert _account_issue(mailbox, cap, pin) is not None


async def run_reader(row, scope, *, client_id="fixture-mail", ttl=7200, enabled=True):
    secret = WorkspaceConnectionSecret(
        connection_id=row.id,
        secret_encrypted=encode_secret_bundle(
            access_token=TOKEN,
            refresh_token="synthetic-refresh",
            expires_at=datetime.now(UTC) + timedelta(seconds=ttl),
            scope=scope,
            client_id=client_id,
        ),
    )

    async def scalars(statement):
        assert statement.get_final_froms()[0].name == "connector_providers"
        return [row.provider_id] if enabled else []

    async def scalar(statement):
        table = statement.get_final_froms()[0].name
        if table == "workspace_connections":
            params = statement.compile().params
            assert (params["tenant_id_1"], params["owner_user_id_1"], params["id_1"]) == (1, 2, 7)
            return row
        assert enabled and table == "workspace_connection_secrets"
        return secret.secret_encrypted

    async def get(cls, pk):
        assert enabled and cls == WorkspaceConnectionSecret and pk == 7
        return secret

    selection = ResourceSelection(
        ResourceKind.MAIL_FOLDER, row.id, "Archive", credential_pin=WorkspaceAccountPin.from_connection(row)
    )
    capability = row.provider_id + ".headers.read"
    binding = SimpleNamespace(name="box", capability=capability, selection=lambda: selection)
    context = SimpleNamespace(
        plan=SimpleNamespace(bindings=[binding]), tenant_id=1, principal_id=2, effective_at=datetime.now(UTC)
    )
    step = SimpleNamespace(bindings=["box"], parameters=None, max_items=20, window=None)
    return await read_headers(
        SimpleNamespace(scalar=scalar, scalars=scalars, get=get),
        context,
        step,
        {},
        [ScopedResource(1, 2, capability, selection)],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected", [False, True])
@pytest.mark.parametrize("scope,client_id", [(oauth.YANDEX_MAIL_SCOPE, "fixture-mail"), (LEGACY_SCOPE, None)])
async def test_oauth_never_uses_password_login_or_retrieves_bodies(
    mailbox, monkeypatch, caplog, rejected, scope, client_id
):
    calls = []

    def target(host, port, *, policy):
        assert (host, port) == ("imap.yandex.ru", 993)
        return SimpleNamespace(host=host, addresses=["203.0.113.1"])

    class IMAP:
        untagged_responses = {"UIDVALIDITY": [b"43"]}

        def __init__(self, host, address):
            assert (host, address) == ("imap.yandex.ru", "203.0.113.1")

        def login(self, *_args):
            pytest.fail("OAuth must never use password LOGIN")

        def authenticate(self, mechanism, callback):
            calls.append(mechanism)
            assert callback(b"") == f"user={LOGIN}\x01auth=Bearer {TOKEN}\x01\x01".encode()
            assert callback(b"provider-error") == b""
            if rejected:
                raise imaplib.IMAP4.error(TOKEN)
            return "OK", []

        def select(self, folder, *, readonly):
            assert folder == '"Archive"' and readonly is True
            calls.append("select")
            return "OK", []

        def uid(self, command, *args):
            calls.append(command)
            if command == "SEARCH":
                assert args == (None, "ALL")
                return "OK", [b"5"]
            assert command == "FETCH" and args == (
                "5",
                "(UID BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID IN-REPLY-TO)]<0.8192>)",
            )
            return "OK", [(b"1 (UID 5)", b"From: author@example.test\r\nSubject: Header only\r\n")]

        def shutdown(self):
            calls.append("closed")

    monkeypatch.setattr(imap_sync, "acquire_outbound_target", target)
    monkeypatch.setattr(imap_sync, "_PinnedIMAP", IMAP)
    monkeypatch.setattr(oauth, "post_oauth_form", lambda *_a, **_kw: pytest.fail("unexpected refresh"))
    if rejected:
        with pytest.raises(TaskRunStopped, match="^reauth_required$") as error:
            await run_reader(mailbox, scope, client_id=client_id)
        assert error.value.auth_provider == "yandex_mail"
        assert calls == ["XOAUTH2", "closed"]
    else:
        result = await run_reader(mailbox, scope, client_id=client_id)
        assert result.count == 1 and result.output[0][:4] == [7, "Archive", 43, 5]
        assert result.output[0][7] == "Header only" and TOKEN not in repr(result)
        assert calls == ["XOAUTH2", "select", "SEARCH", "FETCH", "closed"]
    assert TOKEN not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["", "login:email", "login:email mail:imap_ro mail:smtp"])
async def test_unsupported_grant_stops_before_any_imap_call(mailbox, monkeypatch, scope):
    monkeypatch.setattr(imap_sync, "acquire_outbound_target", lambda *_a, **_kw: pytest.fail("unexpected egress"))
    with pytest.raises(TaskRunStopped, match="^reauth_required$"):
        await run_reader(mailbox, scope)


@pytest.mark.asyncio
async def test_changed_login_and_invalid_folder_policy_never_fall_back(mailbox, monkeypatch):
    monkeypatch.setattr(imap_sync, "acquire_outbound_target", lambda *_a, **_kw: pytest.fail("unexpected egress"))
    mailbox.config["account_login"] = "another@example.test"
    with pytest.raises(TaskRunStopped, match="^reauth_required$"):
        await run_reader(mailbox, oauth.YANDEX_MAIL_SCOPE)
    mailbox.config["account_login"] = LOGIN
    mailbox.config["imap_folders"] = ["invalid;folder"]
    assert imap_sync.get_imap_folders(mailbox) == ()
    with pytest.raises(PermissionError, match="^resource_unavailable$"):
        await run_reader(mailbox, oauth.YANDEX_MAIL_SCOPE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope,client_id,ttl",
    [
        (LEGACY_SCOPE, None, -10),
        (LEGACY_SCOPE, None, 60),
        (LEGACY_SCOPE, "fixture-mail", 7200),
        (LEGACY_SCOPE + " mail:imap_full", None, 7200),
        (oauth.YANDEX_MAIL_SCOPE, None, -10),
    ],
)
async def test_legacy_tokens_cannot_refresh_or_expand_mail_access(mailbox, monkeypatch, scope, client_id, ttl):
    monkeypatch.setattr(oauth, "post_oauth_form", lambda *_a, **_kw: pytest.fail("unexpected refresh"))
    monkeypatch.setattr(imap_sync, "acquire_outbound_target", lambda *_a, **_kw: pytest.fail("unexpected egress"))
    with pytest.raises(TaskRunStopped, match="^reauth_required$"):
        await run_reader(mailbox, scope, client_id=client_id, ttl=ttl)


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["wrong_client", "missing_pair", "shared_client", "empty", "invalid", "large"])
@pytest.mark.parametrize("due", [True, False])
async def test_discovery_checks_issuer_and_refresh_shape_only_when_due(mailbox, monkeypatch, problem, due):
    if problem == "missing_pair":
        monkeypatch.setattr(settings, "YANDEX_MAIL_CLIENT_SECRET", "")
    elif problem == "shared_client":
        monkeypatch.setattr(settings, "YANDEX_DISK_CLIENT_ID", "fixture-mail")

    async def get(cls, pk):
        assert cls == WorkspaceConnectionSecret and pk == mailbox.id
        return WorkspaceConnectionSecret(
            connection_id=pk,
            secret_encrypted=encode_secret_bundle(
                access_token=TOKEN,
                refresh_token={"empty": "", "invalid": "not\nvalid", "large": "x" * 4097}.get(problem, "refresh"),
                expires_at=datetime.now(UTC) + timedelta(seconds=30 if due else 7200),
                scope=oauth.YANDEX_MAIL_SCOPE,
                client_id="different" if problem == "wrong_client" else "fixture-mail",
            ),
        )

    monkeypatch.setattr(oauth, "post_oauth_form", lambda *_a, **_kw: pytest.fail("unexpected refresh"))

    async def scalars(statement):
        assert statement.get_final_froms()[0].name == "connector_providers"
        return [mailbox.provider_id]

    session = SimpleNamespace(get=get, scalars=scalars)
    assert await imap_sync.has_header_grant(session, mailbox) is (not due)
    if due:
        with pytest.raises(imap_sync.ImapSyncError, match="^secret_unavailable$"):
            await imap_sync.header_access_token(session, mailbox)
    else:
        assert await imap_sync.header_access_token(session, mailbox) == TOKEN


@pytest.mark.parametrize("size", [8192, 8193, 20000])
def test_incremental_header_read_probes_one_extra_byte_and_refuses_oversize(size):
    class Client:
        untagged_responses = {"UIDVALIDITY": [b"25"]}

        def select(self, folder, *, readonly):
            assert folder == "Archive" and readonly is True
            return "OK", [b"1"]

        def uid(self, command, *args):
            if command == "SEARCH":
                return "OK", [b"1"]
            assert command == "FETCH"
            assert args == (
                "1",
                "(UID FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES)]<0.8193>)",
            )
            return "OK", [(b"1 (UID 1 FLAGS ())", b"Subject: " + b"x" * (size - 9))]

    def read():
        return imap_sync._fetch_folder_batches_sync(
            Client(),
            folder="Archive",
            stored_uidvalidity=None,
            last_uid=0,
            max_messages=100,
            max_header_bytes=imap_sync.MAX_OAUTH_HEADER_BYTES,
        )

    if size > 8192:
        with pytest.raises(imap_sync.ImapSyncError, match="^invalid_header_response$"):
            read()
    else:
        _, _, batches, _, complete = read()
        assert complete and batches[0][1] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,method", [("gmail", "app_password"), ("yandex_mail", "oauth2")])
async def test_existing_imap_grant_stops_before_secret_or_transport(mailbox, monkeypatch, provider, method):
    mailbox.provider_id = provider
    mailbox.auth_method = method
    monkeypatch.setattr(imap_sync, "acquire_outbound_target", lambda *_a, **_kw: pytest.fail("unexpected egress"))
    monkeypatch.setattr(oauth, "post_oauth_form", lambda *_a, **_kw: pytest.fail("unexpected refresh"))

    with pytest.raises(PermissionError, match="^resource_unavailable$"):
        await run_reader(mailbox, oauth.YANDEX_MAIL_SCOPE, enabled=False)

    assert mailbox.is_active
    assert mailbox.state == "verified"
