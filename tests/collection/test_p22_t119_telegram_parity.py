"""Actor-owned Telegram contract checks on disposable PostgreSQL and fake MTProto reads."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from app.core.database import async_session_maker
from app.models import CollectedItem, PersonalConnectorAuthorization, Platform, Source, WorkspaceAuthorizationGrant
from app.services.monitoring.staging import ContentAdmissionError, _telegram_content_cursor, _write_telegram_items
from app.services.social.connector_authorizations import VerifiedTelegramResult, record_telegram_result
from app.services.social.telegram_grant_access import select_owned_connection, source_grant_selection
from app.services.social.telegram_runtime import _history, telegram_connection_catalog
from app.types import PlatformType, SourceType
from app.web.task_editor import _active_actor_telegram_grant, _reuse_named_source
from tests.shared.connector_accounts import connector_actor, connector_data  # noqa: F401

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _grant(args, suffix):
    return await record_telegram_result(
        **args,
        result=VerifiedTelegramResult(
            subject_id=90000 + suffix, api_id=123, api_hash="SYNTHETIC", session="SYNTHETIC-NOT-A-SESSION"
        ),
    )


async def test_catalog_and_editor_choose_only_current_actors_nonempty_grants(connector_data):
    with connector_actor(connector_data, user=1) as colleague:
        await _grant(colleague, 2)
    with connector_actor(connector_data) as args:
        assert (await telegram_connection_catalog(**args))["connections"] == []
        account, grant = await _grant(args, 1)

        async def choices():
            return (await telegram_connection_catalog(**args))["connections"]

        rows = await choices()
        assert [r["grant_id"] for r in rows] == [grant["grant_id"]]
        assert "subject_key" not in rows[0] and "secret_encrypted" not in rows[0]
        async with async_session_maker() as db:
            chosen = await _active_actor_telegram_grant(db, (args["tenant_id"], args["actor_id"]))
            assert chosen["grant_id"] == grant["grant_id"]
        # Another valid own account is a choice, not a default.
        _, other = await _grant(args, 3)
        both = await choices()
        assert select_owned_connection(both, args["actor_id"]) is None
        assert (
            select_owned_connection(both, args["actor_id"], grant_id=other["grant_id"])["grant_id"] == other["grant_id"]
        )
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(WorkspaceAuthorizationGrant)
                .where(WorkspaceAuthorizationGrant.id == other["grant_id"])
                .values(is_active=False)
            )
            await db.execute(
                update(PersonalConnectorAuthorization)
                .where(PersonalConnectorAuthorization.id == account["authorization_id"])
                .values(secret_encrypted="")
            )
        assert await choices() == []


async def test_global_search_comments_real_staging_and_reactivation(connector_data, monkeypatch):
    with connector_actor(connector_data) as args:
        _, grant = await _grant(args, 4)
        gid = grant["grant_id"]
        async with async_session_maker() as db:
            platform = await db.scalar(select(Platform).where(Platform.platform_type == PlatformType.TELEGRAM))
            source = Source(
                tenant_id=args["tenant_id"],
                platform=platform,
                name="Synthetic search",
                external_id="tg_search:synthetic",
                source_type=SourceType.SEARCH,
                owner_user_id=args["actor_id"],
                is_active=False,
                params={
                    "mode": "user",
                    "token_owner": args["actor_id"],
                    "telegram_authorization": {"grant_id": gid, "authorization_revision": 1},
                    "query": "synthetic",
                },
            )
            db.add(source)
            await db.flush()
            pin = {"grant_id": gid, "authorization_revision": 1, "owner_user_id": args["actor_id"]}
            monkeypatch.setattr("app.web.task_editor._allowed", lambda *unused: True)
            with pytest.raises(ValueError, match="resource_unavailable"):
                await _reuse_named_source(db, source, connector_data.users[1].id, grant=pin)
            assert not source.is_active
            assert await _reuse_named_source(db, source, args["actor_id"], grant=pin) == source.id
            assert source.is_active

            # The two channels both use message number seven. The synthetic private
            # result is not public discovery content and must not enter staging.
            def msg(peer, number=7, public=True):
                return SimpleNamespace(
                    id=number,
                    chat_id=peer,
                    date=datetime(2031, 1, 1, tzinfo=timezone.utc),
                    text="synthetic",
                    chat=SimpleNamespace(broadcast=public, username="synthetic" if public else None),
                )

            calls = []

            class Client:
                async def get_me(self):
                    return SimpleNamespace(id=90004, bot=False)

                async def get_entity(self, reference):
                    raise AssertionError("A SEARCH anchor is not a Telegram username")

                async def iter_messages(self, target, **params):
                    calls.append((target, params))
                    if target is None:
                        assert params["search"] == "synthetic" and "reverse" not in params
                        for message in [msg(-100101), msg(-100202), msg(9, public=False)]:
                            yield message
                    else:
                        yield msg(-100404, 81)

            fence = SimpleNamespace(
                _pin=SimpleNamespace(selection=source_grant_selection(source)),
                _subject_key="90004",
                _inspect=AsyncMock(),
            )
            rows = await _history(Client(), fence, source, 10, search_query="synthetic", include_comments=True)
            ids = {row["external_id"] for row in rows}
            assert ids == {"-100101_7", "-100202_7", "-100101_7_comment_81", "-100202_7_comment_81"}
            assert len(calls) == 3
            assert (
                await _write_telegram_items(db, rows, source, runtime=True, multi_peer=True, advance_cursor=False) == 4
            )
            stored = (
                await db.scalars(select(CollectedItem.external_id).where(CollectedItem.source_id == source.id))
            ).all()
            assert set(stored) == ids and not source.last_item_id
            assert not (source.params or {}).get("telegram_l2_last_item_id")
            await db.rollback()


async def test_direct_reply_does_not_advance_channel_cursor_or_change_push_contract():
    posts = [{"id": "3", "external_id": "-10012_3"}]
    comments = [
        {
            "id": "81",
            "content_type": "comment",
            "parent_id": "3",
            "parent_external_id": "-10012_3",
            "external_id": "-10012_3_comment_81",
        }
    ]
    assert _telegram_content_cursor(posts + comments, "-10012", runtime=True) == 3
    with pytest.raises(ContentAdmissionError, match="content_identity_invalid"):
        _telegram_content_cursor(posts + comments, "-10012")
