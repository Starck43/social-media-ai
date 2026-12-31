"""Generic IMAP aliases honor saved service visibility before accessing credentials."""

import sqlite3
from contextlib import asynccontextmanager, closing
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import dialect

from app.core.config import settings
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION, PROVIDERS
from app.integrations.email.imap_sync import ImapSyncError, ImapSyncService
from app.models import WorkspaceConnection
from app.models.managers import workspace_connection_manager as manager

__source_only__ = True


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", ["GMAIL.COM", "googlemail.com", "yandex.ru", "mail.ru"])
async def test_generic_mail_setup_denied_by_effective_policy(monkeypatch, domain):
    @asynccontextmanager
    async def authorize():
        yield NS(begin=authorize, execute=authorize_query, scalars=visible_catalog)

    async def authorize_query(statement):
        table = statement.get_final_froms()[0].name
        row = {"users": 17, "tenants": 5, "tenant_users": NS(role_id=1), "workspace_roles": "owner"}[table]
        return NS(scalar_one_or_none=lambda: row)

    async def visible_catalog(statement):
        assert statement.get_final_froms()[0].name == "connector_providers"
        return set(PROVIDERS) - {"gmail", "yandex_mail", "mailru_mail"}

    monkeypatch.setattr(manager, "async_session_maker", authorize)
    monkeypatch.setattr(manager, "get_current_user", lambda: NS(id=17, is_active=True))
    with tenant_scope(5), pytest.raises(manager.ConnectionDenied):
        await manager.workspace_connections.save(
            tenant_id=5,
            actor_id=17,
            provider_id="custom_mail",
            method="app_password",
            values={"account_login": f"test@{domain}", "app_password": "test-only"},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["resolve", "sync"])
async def test_saved_generic_gmail_is_denied_before_secret_or_network(operation):
    conn = NS(
        id=31,
        provider_id="custom_mail",
        owner_user_id=17,
        state="verified",
        is_active=True,
        schema_version=CATALOG_VERSION,
        auth_method="app_password",
        config={"account_login": "test@GOOGLEMAIL.COM."},
    )

    async def visible_catalog(statement):
        assert statement.get_final_froms()[0].name == "connector_providers"
        return set(PROVIDERS) - {"gmail"}

    async def connection_query(statement):
        assert statement.get_final_froms()[0].name == "workspace_connections"
        return NS(scalar_one_or_none=lambda: conn)

    session = NS(scalars=visible_catalog, execute=connection_query)
    if operation == "resolve":
        with pytest.raises(manager.ConnectionDenied):
            await manager._connection(session, 5, 17, 31)
    else:
        with tenant_scope(5), pytest.raises(ImapSyncError, match="connection_unavailable"):
            await ImapSyncService().sync_connection(session, connection_id=31)
    assert conn.is_active and conn.state == "verified"


def test_effective_mail_visibility_keeps_unrelated_domains_and_respects_override():
    from app.services.connections.visibility import connection_visible_clause

    addresses = ["test@Gmail.com. ", "test@googlemail.com", "test@sub.gmail.com", "test@example.com", "test@mail.ru"]
    with closing(sqlite3.connect(":memory:")) as db:
        for hidden, expected in [
            ({"gmail", "mailru_mail"}, addresses[2:4]),
            ({"mailru_mail"}, addresses[:4]),
            ({"custom_mail"}, []),
        ]:
            query = select(WorkspaceConnection.config["account_login"].as_string()).where(
                connection_visible_clause(frozenset(hidden))
            )
            sql = str(query.compile(dialect=dialect(), compile_kwargs={"literal_binds": True}))
            rows = db.execute(
                "WITH workspace_connections(provider_id,config) AS (VALUES "
                + ",".join("('custom_mail',json_object('account_login',?))" for _ in addresses)
                + ") "
                + sql.replace(settings.DB_SCHEMA + ".", ""),
                addresses,
            )
            assert [row[0] for row in rows] == expected
