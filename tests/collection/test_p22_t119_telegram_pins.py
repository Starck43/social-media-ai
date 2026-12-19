"""Source-only adapter pin contract, never opens a DB, credential or provider connection."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.collection.context import build_collection_context
from app.services.social.connector_authorizations import AuthorizationUnavailable

__source_only__ = True


@pytest.mark.asyncio
async def test_adapter_forwards_the_exact_scope_on_every_actor_read():
    client = SimpleNamespace(
        **{
            name: AsyncMock(return_value=[])
            for name in ("search_groups", "search_users", "search_posts", "fetch_comments", "fetch_profiles")
        }
    )
    c = build_collection_context({}, platform="telegram", source_id=33, telegram_scope=(13, 21, 34, 5))
    adapter = c.adapter(client)
    await adapter.search_communities("q", None, 2, None)
    await adapter.search_people("q", None, 2, None)
    await adapter.search_posts("q", None, None, 3, None)
    await adapter.fetch_comments({"id": "9", "source_external_id": "-100123"}, 2, None)
    await adapter.fetch_profiles(["1"])
    scope = dict(tenant_id=13, actor_id=21, grant_id=34, authorization_revision=5)
    for call in vars(client).values():
        call.assert_awaited_once()
        assert call.await_args.kwargs.items() >= scope.items()
    unbound = build_collection_context({}, platform="telegram").adapter(client)
    with pytest.raises(AuthorizationUnavailable):
        await unbound.search_people("q", None, 2, None)
    client.search_users.assert_awaited_once()
