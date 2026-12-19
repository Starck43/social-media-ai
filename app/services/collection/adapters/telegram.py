"""Telegram collection adapter: full read-only search, pull, comments and profiles.

Uses the fenced MTProto actor-grant runtime via ``TelegramClient`` while
honestly reporting unsupported MTProto gaps (city lookup, likes, reposts).
Minimal stub clients that only expose ``collect_data`` continue to receive
explicit ``Page.unsupported(...)`` responses.
"""

from __future__ import annotations

from typing import Any, Sequence

from app.services.collection.adapters.base import CollectionProvider
from app.services.collection.pages import (
    Candidate,
    CityRef,
    Item,
    Page,
    Profile,
    ProviderCapabilities,
)
from app.services.social.tg_client import TelegramClient

TELEGRAM_CAPABILITIES = ProviderCapabilities(
    city_lookup=False,
    people_search=True,
    community_search=True,
    post_search=True,
    wall=True,
    comments=True,
    likes=False,
    reposts=False,
    profiles=True,
)


class TelegramCollectionAdapter(CollectionProvider):
    """Telegram search, channel pull, discussion comments and profiles."""

    platform = "telegram"
    capabilities = TELEGRAM_CAPABILITIES

    def __init__(
        self, client: TelegramClient, *, tenant_id=None, actor_id=None, grant_id=None, authorization_revision=None
    ) -> None:
        self.client = client
        self._scope = dict(
            tenant_id=tenant_id, actor_id=actor_id, grant_id=grant_id, authorization_revision=authorization_revision
        )

    def _read_scope(self):
        from app.services.social.connector_authorizations import AuthorizationUnavailable

        if any(type(v) is not int or v <= 0 for v in self._scope.values()):
            raise AuthorizationUnavailable()
        return self._scope

    async def resolve_city(self, name: str) -> CityRef | None:
        return None

    async def search_people(
        self,
        query: str,
        city: CityRef | None,
        limit: int,
        cursor: str | None,
    ) -> Page[Candidate]:
        search = getattr(self.client, "search_users", None)
        if not callable(search):
            return Page.unsupported("telegram_people_search_unsupported")
        cap = max(1, int(limit))
        rows = await search(query, count=cap, **self._read_scope())
        candidates = tuple(self._candidate(row, kind="person") for row in rows[:cap] if isinstance(row, dict))
        return Page(items=candidates, next_cursor=None, limit_reached=len(rows) >= cap)

    async def search_communities(
        self,
        query: str,
        city: CityRef | None,
        limit: int,
        cursor: str | None,
    ) -> Page[Candidate]:
        search = getattr(self.client, "search_groups", None)
        if not callable(search):
            return Page.unsupported("telegram_community_search_unsupported")
        cap = max(1, int(limit))
        rows = await search(query, count=cap, **self._read_scope())
        candidates = tuple(self._candidate(row, kind="community") for row in rows[:cap] if isinstance(row, dict))
        return Page(items=candidates, next_cursor=None, limit_reached=len(rows) >= cap)

    async def search_posts(
        self,
        query: str,
        since: Any,
        until: Any,
        limit: int,
        cursor: str | None,
        owner_ids: Sequence[str] | None = None,
    ) -> Page[Item]:
        search = getattr(self.client, "search_posts", None)
        if not callable(search):
            return Page.unsupported("telegram_post_search_unsupported")
        cap = max(1, int(limit))
        rows = await search(
            query,
            since=since,
            until=until,
            count=cap,
            owner_ids=list(owner_ids) if owner_ids else None,
            **self._read_scope(),
        )
        items = tuple(self._item(row) for row in rows[:cap] if isinstance(row, dict))
        return Page(items=items, next_cursor=None, limit_reached=len(rows) >= cap)

    async def fetch_wall(
        self,
        source: Any,
        since: Any,
        until: Any,
        limit: int,
        cursor: str | None,
    ) -> Page[Item]:
        items = await self.client.collect_data(source, "posts")
        rows = [self._item(item) for item in items if isinstance(item, dict)]
        bounded = rows[: max(1, int(limit))]
        next_cursor = None
        if len(rows) > len(bounded) and bounded:
            next_cursor = str(bounded[-1].get("external_id") or "")
        return Page(
            items=tuple(bounded),
            next_cursor=next_cursor,
            limit_reached=len(rows) >= limit,
        )

    async def fetch_comments(
        self,
        post: Item,
        limit: int,
        cursor: str | None,
    ) -> Page[Item]:
        fetcher = getattr(self.client, "fetch_comments", None)
        if not callable(fetcher):
            return Page.unsupported("telegram_comments_unsupported")
        chat_ref = str(post.get("source_external_id") or post.get("peer_id") or "").strip()
        raw_id = post.get("id")
        if not chat_ref or raw_id is None or not str(raw_id).isdigit():
            return Page(items=(), next_cursor=None, limit_reached=False)
        cap = max(1, int(limit))
        rows = await fetcher(chat_ref, int(raw_id), count=cap, **self._read_scope())
        items = tuple(
            {**row, "platform": row.get("platform") or "telegram", "content_type": "comment"}
            for row in rows[:cap]
            if isinstance(row, dict)
        )
        return Page(items=items, next_cursor=None, limit_reached=len(rows) >= cap)

    async def fetch_likes(
        self,
        post: Item,
        limit: int,
        cursor: str | None,
    ) -> Page[Candidate]:
        return Page.unsupported("telegram_likes_unsupported")

    async def fetch_reposts(
        self,
        post: Item,
        limit: int,
        cursor: str | None,
    ) -> Page[Candidate]:
        return Page.unsupported("telegram_reposts_unsupported")

    async def fetch_profiles(self, ids: Sequence[str]) -> list[Profile]:
        fetcher = getattr(self.client, "fetch_profiles", None)
        if not callable(fetcher):
            return []
        rows = await fetcher(list(ids), **self._read_scope())
        profiles: list[Profile] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            ext_id = str(row.get("external_id") or row.get("id") or "").strip()
            if not ext_id:
                continue
            profiles.append(
                Profile(
                    platform="telegram",
                    external_id=ext_id,
                    name=str(row.get("name") or ext_id),
                    screen_name=row.get("screen_name"),
                    bio=row.get("description"),
                    raw=row,
                )
            )
        return profiles

    @staticmethod
    def _candidate(row: dict[str, Any], *, kind: str) -> Candidate:
        ext_id = str(row.get("external_id") or row.get("id") or "").strip()
        return Candidate(
            platform="telegram",
            kind=kind,
            external_id=ext_id,
            name=str(row.get("name") or ext_id),
            screen_name=row.get("screen_name"),
            members_count=row.get("members_count"),
            description=row.get("description"),
            raw=row,
        )

    @staticmethod
    def _item(item: dict[str, Any]) -> Item:
        return {
            **item,
            "platform": item.get("platform") or "telegram",
            "content_type": item.get("content_type") or "post",
        }
