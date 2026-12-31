"""Mail recommendations rank currently visible sender accounts."""

import sqlite3
from contextlib import closing
from types import SimpleNamespace as NS

import pytest
from sqlalchemy.dialects.sqlite import dialect

from app.core.config import settings
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import PROVIDERS
from app.services.communications import outbox_store
from app.services.communications.recommend import recommend_channel

__source_only__ = True


@pytest.mark.asyncio
@pytest.mark.parametrize("hidden", ["mailru_mail", "yandex_mail"])
async def test_hidden_sender_does_not_take_first_recommendation_slot(monkeypatch, hidden):
    other = {"mailru_mail": "yandex_mail", "yandex_mail": "mailru_mail"}[hidden]
    checked_routes = []

    async def check_route(session, message, target, now):
        assert (message.tenant_id, message.author_id, message.contact_id, message.purpose) == (
            5,
            17,
            22,
            "transactional",
        )
        assert (target.channel, target.identity_id) == ("email", 29)
        checked_routes.append(target.connection_id)
        if target.connection_id == 31:
            raise outbox_store.OutboxUnavailable("connection_unavailable")
        assert target.connection_id == 32
        return None, None, NS(config={"account_login": "sender@example.com", "send_enabled": True}), None

    async def scalar(statement):
        return {
            "users": 17,
            "tenants": 5,
            "tenant_users": NS(role_id=1),
            "workspace_roles": "owner",
            "contacts": NS(preferred_channel=None),
            "contact_channel_stats": None,
        }[statement.get_final_froms()[0].name]

    async def scalars(statement):
        assert statement.get_final_froms()[0].name == "connector_providers"
        return set(PROVIDERS) - {hidden}

    async def execute(statement):
        sql = str(statement.compile(dialect=dialect(), compile_kwargs={"literal_binds": True}))
        with closing(sqlite3.connect(":memory:")) as db:
            pair = db.execute(
                "WITH contact_identities(id,tenant_id,contact_id,connection_id,kind,verified) "
                "AS (VALUES (29,5,22,NULL,'email',1)), "
                "sender_config(config) AS (VALUES (json_object('send_enabled',json('true'),"
                "'account_login','sender@example.com'))), "
                "workspace_connections(id,tenant_id,owner_user_id,provider_id,state,is_active,auth_method,config) "
                "AS (SELECT 31,5,17,?,'verified',1,'app_password',config FROM sender_config "
                "UNION ALL SELECT 32,5,17,?,'verified',1,'app_password',config FROM sender_config), "
                "workspace_connection_secrets(connection_id,secret_encrypted) "
                "AS (VALUES (31,'synthetic'),(32,'synthetic')) " + sql.replace(settings.DB_SCHEMA + ".", ""),
                (hidden, other),
            ).fetchone()
        return NS(first=lambda: pair)

    monkeypatch.setattr(outbox_store, "resolve_route", check_route)
    session = NS(scalar=scalar, scalars=scalars, execute=execute)
    with tenant_scope(5), permission_scope(NS(id=17, is_active=True), is_owner=True):
        result = await recommend_channel(session, 22, "transactional")
    assert checked_routes == [32]
    assert result.channel == "email"
