"""VK collection adapter: normalised pages over the existing VKClient.

The adapter reuses the client's token/layer rules and normalisation. It never
writes rows, advances `last_checked` or calls a model. Stage C wires it to the
collector; stage B exercises it with mocked client responses.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence

from app.core.config import settings
from app.services.collection.adapters.base import CollectionProvider
from app.services.collection.pages import (
    Candidate,
    CityRef,
    CollectionProviderError,
    Item,
    Page,
    Profile,
    ProviderCapabilities,
    decode_offset_cursor,
    encode_offset_cursor,
)
from app.services.social.credentials import AuthorizationRequired
from app.services.social.rate_limit import SourceRateLimited
from app.services.social.vk_client import VKClient
from app.types import SourceType
from app.utils.date_parsing import to_unix_timestamp, universal_date_parser

VK_CAPABILITIES = ProviderCapabilities(
    city_lookup=True,
    people_search=True,
    community_search=True,
    post_search=True,
    wall=True,
    comments=True,
    likes=True,
    reposts=True,
    profiles=True,
)

_SEARCH_CEILING = 1000
_PAGE_CEILING = 100


class VKCollectionAdapter(CollectionProvider):
    """Typed collection primitives for VK."""

    platform = "vk"
    capabilities = VK_CAPABILITIES

    def __init__(self, client: VKClient, *, owner_user_id: int | None = None) -> None:
        self.client = client
        self.owner_user_id = owner_user_id

    async def resolve_city(self, name: str) -> CityRef | None:
        try:
            cities = await self.client.get_cities(name, owner_user_id=self.owner_user_id, count=5)
        except Exception as error:  # noqa: BLE001 - translated to a bounded provider error
            self._raise_translated(error)
        if not cities:
            return None
        first = cities[0]
        return CityRef(
            id=_as_int(first.get("id")),
            title=str(first.get("title") or name),
            region=first.get("region"),
            country=first.get("country"),
            raw=dict(first),
        )

    async def search_people(
        self,
        query: str,
        city: CityRef | None,
        limit: int,
        cursor: str | None,
    ) -> Page[Candidate]:
        offset = decode_offset_cursor(cursor)
        count = _page_size(limit)
        try:
            rows = await self.client.search_users(
                query,
                owner_user_id=self.owner_user_id,
                city_id=city.id if city is not None else None,
                offset=offset,
                count=count,
            )
        except Exception as error:  # noqa: BLE001
            self._raise_translated(error)
        candidates = _valid_candidates(self._person(row) for row in rows)
        return self._page(
            candidates,
            raw_count=len(rows),
            offset=offset,
            page_size=count,
            limit=limit,
            total=None,
            search=False,
            warnings=(),
        )

    async def search_communities(
        self,
        query: str,
        city: CityRef | None,
        limit: int,
        cursor: str | None,
    ) -> Page[Candidate]:
        offset = decode_offset_cursor(cursor)
        count = _page_size(limit)
        try:
            rows = await self.client.search_groups(
                query,
                owner_user_id=self.owner_user_id,
                city_id=city.id if city is not None else None,
                offset=offset,
                count=count,
            )
        except Exception as error:  # noqa: BLE001
            self._raise_translated(error)
        candidates = _valid_candidates(self._community(row) for row in rows)
        return self._page(
            candidates,
            raw_count=len(rows),
            offset=offset,
            page_size=count,
            limit=limit,
            total=None,
            search=False,
            warnings=(),
        )

    async def search_videos(
        self,
        query: str,
        limit: int,
        cursor: str | None,
    ) -> Page[Candidate]:
        """`video.search`: typed video results (P8-T46).

        Mocked contract while Q-5 owns live method/profile evidence; a video
        result is a candidate, never a Source. The `video.search` ceiling is
        offset-bounded like the other VK search methods.
        """
        return await self._category_search_page("video.search", query, limit, cursor, self._video, {"extended": 1})

    async def search_apps(
        self,
        query: str,
        limit: int,
        cursor: str | None,
    ) -> Page[Candidate]:
        """`apps.getCatalog` with the official `q` catalog search string (P8-T47).

        Mocked contract while Q-5 owns live method/profile evidence; an app or
        game result is a candidate, never a Source. Official quota note: the
        method allows at most 60 requests per minute per IP or id. Paging bounds
        do not enforce a cross-client minute quota; Q-5 still gates enablement.
        """
        return await self._category_search_page(
            "apps.getCatalog", query, limit, cursor, self._app, {"extended": 1, "platform": "web"}
        )

    async def search_market_items(
        self,
        query: str,
        owner_id: int,
        limit: int,
        cursor: str | None,
    ) -> Page[Candidate]:
        """`market.search` scoped to the selected owner/community (P8-T48).

        Mocked contract while Q-5 owns live method/profile evidence; a market
        item is a candidate, never a Source unless the user explicitly adds a
        supported target. ``owner_id`` is required and negative for communities,
        exactly as VK scopes market catalogues.
        """
        if type(owner_id) is not int or owner_id == 0:
            raise CollectionProviderError("vk_owner_invalid", "market search requires a numeric owner id")
        return await self._category_search_page(
            "market.search", query, limit, cursor, self._market_item, {"owner_id": owner_id, "extended": 1}
        )

    async def search_audios(
        self,
        query: str,
        limit: int,
        cursor: str | None,
    ) -> Page[Candidate]:
        """`audio.search` typed mapper, unreachable from the category registry.

        VK disabled the public audio API on 2016-12-16 and the official method
        index has no Audio/Music section, so the registry marks `music`
        `unsupported` (`no_promised_public_search_method`) with no adapter
        binding. This mapper is retained as a token-free contract fixture only:
        nothing in the product dispatches it, and no audio scope may be
        requested for post research. An audio result is never a Source.
        """
        return await self._category_search_page("audio.search", query, limit, cursor, self._audio, {})

    async def _category_search_page(
        self,
        method: str,
        query: str,
        limit: int,
        cursor: str | None,
        convert: Callable[[Mapping[str, Any]], Candidate],
        extra_params: dict[str, Any],
    ) -> Page[Candidate]:
        """One bounded category read, with no retry/fan-out or token resolution here.

        The client owns bounded rate-limit retries. Count raw slots for paging,
        not valid candidates, so partial data cannot repeat or skip a page.
        """
        offset = decode_offset_cursor(cursor)
        count = _page_size(limit)
        if offset >= _SEARCH_CEILING:
            return Page(warnings=("vk_search_offset_ceiling",))
        count = min(count, _SEARCH_CEILING - offset)
        params = {**extra_params, "q": query, "count": count, "offset": offset}
        try:
            data = await self.client._search_response(method, params, self.owner_user_id, require_user=False)
        except Exception as error:  # noqa: BLE001 - never expose provider text
            _raise_category_search_error(error)
        warnings: list[str] = []
        if data is not None and not isinstance(data, Mapping):
            warnings.append("vk_search_partial_response")
        raw_items = data.get("items") if isinstance(data, Mapping) else None
        if raw_items is None:
            raw_items = []
        elif not isinstance(raw_items, (list, tuple)):
            warnings.append("vk_search_partial_response")
            raw_items = []
        if len(raw_items) > count:
            warnings.append("vk_search_partial_response")
        rows = raw_items[:count]
        candidates = _valid_candidates(convert(row) for row in rows if isinstance(row, Mapping))
        if method == "market.search":
            candidates = [item for item in candidates if item["evidence"]["owner_id"] == extra_params["owner_id"]]
        if len(candidates) != len(rows):
            warnings.append("vk_search_partial_response")
        if offset + len(rows) >= _SEARCH_CEILING:
            warnings.append("vk_search_offset_ceiling")
        total = _as_int(data.get("count")) if isinstance(data, Mapping) else None
        return self._page(
            candidates,
            raw_count=len(rows),
            offset=offset,
            page_size=count,
            limit=limit,
            total=total,
            search=True,
            warnings=tuple(dict.fromkeys(warnings)),
        )

    async def search_posts(
        self,
        query: str,
        since: Any,
        until: Any,
        limit: int,
        cursor: str | None,
        owner_ids: Sequence[str] | None = None,
    ) -> Page[Item]:
        offset = decode_offset_cursor(cursor)
        count = _page_size(limit)
        params: dict[str, Any] = {
            "q": query,
            "count": count,
            "offset": offset,
            "extended": 1,
            "fields": "screen_name,is_closed,type,members_count",
        }
        start_time = _timestamp(since)
        end_time = _timestamp(until)
        if start_time is not None:
            params["start_time"] = start_time
        if end_time is not None:
            params["end_time"] = end_time

        previous_profiles = getattr(self.client, "_profile_names", None)
        previous_groups = getattr(self.client, "_group_names", None)
        previous_filter = getattr(self.client, "_owner_ids_filter", None)
        try:
            self.client._profile_names = {}
            self.client._group_names = {}
            self.client._owner_ids_filter = {str(value) for value in owner_ids} if owner_ids else None
            try:
                data = await self.client._search_response(
                    "newsfeed.search",
                    params,
                    self.owner_user_id,
                    require_user=False,
                )
            except Exception as error:  # noqa: BLE001
                self._raise_translated(error)
            raw_items = self.client._extract_items_from_response({"response": data})
            normalized = self.client._normalize_response({"response": data}, SourceType.SEARCH)
            normalized = self._filter_window(normalized, since, until)
            items = [self._item(row) for row in normalized]
        finally:
            self.client._profile_names = previous_profiles
            self.client._group_names = previous_groups
            self.client._owner_ids_filter = previous_filter

        total = _as_int(data.get("total_count")) or _as_int(data.get("count"))
        warnings: list[str] = []
        if offset + len(raw_items) >= _SEARCH_CEILING:
            warnings.append("vk_search_offset_ceiling")
        return self._page(
            items,
            raw_count=len(raw_items),
            offset=offset,
            page_size=count,
            limit=limit,
            total=total,
            search=True,
            warnings=tuple(warnings),
        )

    async def fetch_wall(
        self,
        source: Any,
        since: Any,
        until: Any,
        limit: int,
        cursor: str | None,
    ) -> Page[Item]:
        offset = decode_offset_cursor(cursor)
        count = _page_size(limit)
        token = await self._ensure_token()
        source_type = _source_type(source)
        owner_id = _owner_id(self.client, source, source_type)
        params: dict[str, Any] = {
            "access_token": token,
            "v": _api_version(self.client),
            "owner_id": owner_id,
            "count": count,
            "offset": offset,
            "extended": 1,
            "filter": "all",
        }
        start_time = _timestamp(since)
        end_time = _timestamp(until)
        if start_time is not None:
            params["start_time"] = start_time
        if end_time is not None:
            params["end_time"] = end_time

        previous_profiles = getattr(self.client, "_profile_names", None)
        previous_groups = getattr(self.client, "_group_names", None)
        try:
            self.client._profile_names = {}
            self.client._group_names = {}
            try:
                response = await self.client._fetch_page("wall.get", params)
            except Exception as error:  # noqa: BLE001
                self._raise_translated(error)
            raw_items = self.client._extract_items_from_response(response)
            normalized = self.client._normalize_response(response, source_type)
            normalized = self._filter_window(normalized, since, until)
            items = [self._item(row) for row in normalized]
        finally:
            self.client._profile_names = previous_profiles
            self.client._group_names = previous_groups

        data = response.get("response", {}) if isinstance(response, dict) else {}
        total = _as_int(data.get("count"))
        return self._page(
            items,
            raw_count=len(raw_items),
            offset=offset,
            page_size=count,
            limit=limit,
            total=total,
            search=False,
            warnings=(),
        )

    async def fetch_comments(
        self,
        post: Item,
        limit: int,
        cursor: str | None,
    ) -> Page[Item]:
        offset = decode_offset_cursor(cursor)
        count = _page_size(limit)
        token = await self._ensure_token()
        owner_id = _post_owner_id(post)
        post_id = _post_id(post)
        post_external_id = str(post.get("external_id") or f"{owner_id}_{post_id}")
        from app.services.task_search_batches import current_batch

        batch = current_batch.get()
        if batch and post_external_id in batch.replies:
            offset = batch.replies[post_external_id].get("offset", offset)
            count = min(count, batch.left("comments"), batch.comment_capacity)
            if not count:
                batch.stop("unknown")
        params = {
            "access_token": token,
            "v": _api_version(self.client),
            "owner_id": owner_id,
            "post_id": post_id,
            "count": count,
            "offset": offset,
            "extended": 1,
            "fields": "screen_name,city,verified,followers_count",
        }
        try:
            response = await self.client._fetch_page("wall.getComments", params)
        except Exception as error:  # noqa: BLE001
            self._raise_translated(error)
        data = response.get("response", {}) if isinstance(response, dict) else {}
        raw_items = data.get("items") or []
        profiles = {
            _as_int(profile.get("id")): profile
            for profile in (data.get("profiles") or [])
            if isinstance(profile, dict) and profile.get("id") is not None
        }
        for group in data.get("groups") or []:
            if isinstance(group, dict) and group.get("id") is not None:
                gid = _as_int(group.get("id"))
                if gid is not None:
                    profiles[-abs(gid)] = group
        items = [
            self._comment(
                item, owner_id=owner_id, post_id=post_id, post_external_id=post_external_id, profiles=profiles
            )
            for item in raw_items
            if isinstance(item, dict)
        ]
        total = _as_int(data.get("count"))
        if batch and post_external_id in batch.replies:
            state = batch.replies[post_external_id]
            position = offset + len(raw_items)
            if "total" in state and state["total"] != total:
                # Deletions can shift a VK offset. Restart the thread with deduplication.
                state.clear()
                batch.reason = "unknown"
            elif position >= total if total is not None else len(raw_items) < count:
                del batch.replies[post_external_id]
            else:
                state.update(offset=position, total=total)
        return self._page(
            items,
            raw_count=len(raw_items),
            offset=offset,
            page_size=count,
            limit=limit,
            total=total,
            search=False,
            warnings=(),
        )

    async def fetch_likes(
        self,
        post: Item,
        limit: int,
        cursor: str | None,
    ) -> Page[Candidate]:
        offset = decode_offset_cursor(cursor)
        count = _page_size(limit)
        token = await self._ensure_token()
        owner_id = _post_owner_id(post)
        post_id = _post_id(post)
        params = {
            "access_token": token,
            "v": _api_version(self.client),
            "type": "post",
            "owner_id": owner_id,
            "item_id": post_id,
            "count": count,
            "offset": offset,
            "extended": 1,
            "fields": "screen_name,city,verified,followers_count",
        }
        try:
            response = await self.client._fetch_page("likes.getList", params)
        except Exception as error:  # noqa: BLE001
            self._raise_translated(error)
        data = response.get("response", {}) if isinstance(response, dict) else {}
        raw_items = data.get("items") or []
        candidates = _valid_candidates(
            self._person(row if isinstance(row, Mapping) else {"id": row})
            for row in raw_items
            if isinstance(row, Mapping) or isinstance(row, (int, str))
        )
        total = _as_int(data.get("count"))
        return self._page(
            candidates,
            raw_count=len(raw_items),
            offset=offset,
            page_size=count,
            limit=limit,
            total=total,
            search=False,
            warnings=(),
        )

    async def fetch_reposts(
        self,
        post: Item,
        limit: int,
        cursor: str | None,
    ) -> Page[Candidate]:
        offset = decode_offset_cursor(cursor)
        count = _page_size(limit)
        token = await self._ensure_token()
        owner_id = _post_owner_id(post)
        post_id = _post_id(post)
        params = {
            "access_token": token,
            "v": _api_version(self.client),
            "owner_id": owner_id,
            "post_id": post_id,
            "count": count,
            "offset": offset,
            "extended": 1,
            "fields": "screen_name,city,verified,followers_count",
        }
        try:
            response = await self.client._fetch_page("wall.getReposts", params)
        except Exception as error:  # noqa: BLE001
            self._raise_translated(error)
        data = response.get("response", {}) if isinstance(response, dict) else {}
        raw_items = data.get("items") or []
        profiles_by_id = {
            _as_int(profile.get("id")): profile
            for profile in (data.get("profiles") or [])
            if isinstance(profile, dict) and profile.get("id") is not None
        }
        groups_by_id = {
            -abs(_as_int(group.get("id"))): group
            for group in (data.get("groups") or [])
            if isinstance(group, dict) and group.get("id") is not None and _as_int(group.get("id")) is not None
        }
        has_extended = bool(profiles_by_id or groups_by_id)
        candidates = []
        for row in raw_items:
            if isinstance(row, Mapping):
                actor_id = _as_int(row.get("from_id"))
                if actor_id is None:
                    actor_id = _as_int(row.get("owner_id"))
                if has_extended and actor_id is not None:
                    if actor_id in profiles_by_id:
                        candidate = self._person(profiles_by_id[actor_id])
                    elif actor_id in groups_by_id:
                        grp = groups_by_id[actor_id]
                        screen_name = grp.get("screen_name")
                        candidate = {
                            "platform": "vk",
                            "kind": "person",
                            "external_id": str(actor_id),
                            "name": grp.get("name"),
                            "url": (
                                f"https://vk.com/{screen_name}"
                                if screen_name
                                else f"https://vk.com/club{abs(actor_id)}"
                            ),
                            "city": grp.get("city"),
                            "metrics": {
                                "followers_count": grp.get("members_count"),
                                "verified": grp.get("verified"),
                            },
                            "evidence": {},
                        }
                    else:
                        candidate = self._person({"id": actor_id})
                else:
                    profile = row.get("user") if isinstance(row.get("user"), Mapping) else row
                    candidate = self._person(profile)
            elif isinstance(row, (int, str)):
                candidate = self._person({"id": row})
            else:
                continue
            if candidate["external_id"]:
                candidates.append(candidate)
        total = _as_int(data.get("count"))
        return self._page(
            candidates,
            raw_count=len(raw_items),
            offset=offset,
            page_size=count,
            limit=limit,
            total=total,
            search=False,
            warnings=(),
        )

    async def fetch_video_player(self, *, owner_id: int, video_id: int) -> str | None:
        """Fetch embeddable VK player URL for a single video via `video.get`."""
        token = await self._ensure_token()
        params = {
            "access_token": token,
            "v": _api_version(self.client),
            "videos": f"{owner_id}_{video_id}",
            "count": 1,
        }
        try:
            response = await self.client._fetch_page("video.get", params)
        except Exception as error:  # noqa: BLE001
            self._raise_translated(error)
        data = response.get("response", {}) if isinstance(response, dict) else {}
        items = data.get("items") or []
        if not items or not isinstance(items[0], Mapping):
            return None
        player = items[0].get("player")
        return player if isinstance(player, str) and player.strip() else None

    async def fetch_profiles(self, ids: Sequence[str]) -> list[Profile]:
        token = await self._ensure_token()
        users = [str(value).lstrip("-") for value in ids if str(value).lstrip("-").isdigit() and int(value) > 0]
        groups = [str(abs(int(value))) for value in ids if str(value).lstrip("-").isdigit() and int(value) < 0]
        profiles: list[Profile] = []
        if users:
            response = await self.client._fetch_page(
                "users.get",
                {
                    "access_token": token,
                    "v": _api_version(self.client),
                    "user_ids": ",".join(users),
                    "fields": "screen_name,city,verified,followers_count,occupation",
                },
            )
            profiles.extend(self._profile(row) for row in _response_items(response))
        if groups:
            response = await self.client._fetch_page(
                "groups.getById",
                {
                    "access_token": token,
                    "v": _api_version(self.client),
                    "group_ids": ",".join(groups),
                    "fields": "city,description,members_count,activity,verified",
                },
            )
            profiles.extend(self._community(row) for row in _response_items(response))
        return profiles

    async def _ensure_token(self) -> str:
        try:
            token = self.client._token()
            if token:
                return token
            token = await self.client._search_token(self.owner_user_id, require_user=False)
        except Exception as error:  # noqa: BLE001
            self._raise_translated(error)
        self.client._access_token = token
        return token

    def _filter_window(self, rows: list[dict[str, Any]], since: Any, until: Any) -> list[dict[str, Any]]:
        # `wall.get` ignores start_time/end_time, so the window is enforced
        # client-side exactly as the existing collector does. The API params are
        # still sent for methods that do honour them.
        if since:
            rows = self.client._filter_items_by_date(rows, since)
        if until:
            rows = self.client._filter_items_before_date(rows, until)
        return rows

    def _page(
        self,
        items: list[Any],
        *,
        raw_count: int,
        offset: int,
        page_size: int,
        limit: int,
        total: int | None,
        search: bool,
        warnings: tuple[str, ...],
    ) -> Page[Any]:
        limit_reached = raw_count >= limit
        next_offset = offset + raw_count
        exhausted = raw_count < page_size
        if total is not None:
            exhausted = exhausted or next_offset >= total
        if search:
            exhausted = exhausted or next_offset >= _SEARCH_CEILING
        next_cursor = None if limit_reached or exhausted else encode_offset_cursor(next_offset)
        return Page(
            items=tuple(items),
            next_cursor=next_cursor,
            limit_reached=limit_reached,
            total_available=total,
            warnings=warnings,
        )

    @staticmethod
    def _item(row: Mapping[str, Any]) -> Item:
        published = row.get("date")
        if isinstance(published, datetime) and published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
        item: dict[str, Any] = {
            "platform": "vk",
            "content_type": "post",
            "external_id": row.get("external_id") or row.get("id"),
            "text": row.get("text") or "",
            "published_at": published,
            "author": row.get("author"),
            "metrics": {
                "reactions": row.get("reactions"),
                "comments": row.get("comments"),
                "shares": row.get("shares"),
                "views": row.get("views"),
                "metric_availability": row.get("metric_availability"),
            },
            "permalink": row.get("permalink"),
            "owner_id": row.get("owner_id"),
            "post_id": row.get("id"),
            "source_type": row.get("source_type"),
        }
        if "attachments" in row and isinstance(row.get("attachments"), list):
            item["attachments"] = [dict(att) for att in row["attachments"] if isinstance(att, dict)]
        for extra_key in ("has_attachments", "attachment_types", "media_type"):
            if extra_key in row:
                item[extra_key] = row[extra_key]
        return item

    @staticmethod
    def _comment(
        row: Mapping[str, Any],
        *,
        owner_id: int,
        post_id: int,
        post_external_id: str,
        profiles: Mapping[int, Mapping[str, Any]],
    ) -> Item:
        comment_id = row.get("id")
        author_id = _as_int(row.get("from_id"))
        profile = profiles.get(author_id) if author_id is not None else None
        author = None
        if author_id is not None:
            author = {"platform": "vk", "external_id": str(author_id), "id": author_id}
            name = _profile_name(profile) if profile is not None else None
            if name:
                author["name"] = name
        published = _datetime(row.get("date"))
        comment_item: dict[str, Any] = {
            "platform": "vk",
            "content_type": "comment",
            "external_id": f"{post_external_id}:{comment_id}",
            "parent_external_id": post_external_id,
            "text": row.get("text") or "",
            "published_at": published,
            "author": author,
            "metrics": {
                "reactions": (row.get("likes") or {}).get("count") if isinstance(row.get("likes"), dict) else None,
            },
            "permalink": f"https://vk.com/wall{owner_id}_{post_id}?reply={comment_id}",
            "owner_id": owner_id,
            "post_id": post_id,
            "comment_id": comment_id,
        }
        if "attachments" in row and isinstance(row.get("attachments"), list):
            comment_item["attachments"] = VKClient._normalize_direct_attachments(row["attachments"])
        return comment_item

    @staticmethod
    def _person(row: Mapping[str, Any]) -> Candidate:
        external_id = row.get("external_id") or row.get("id") or row.get("user_id")
        username = row.get("screen_name")
        return {
            "platform": "vk",
            "kind": "person",
            "external_id": str(external_id) if external_id is not None else None,
            "name": row.get("name") or _profile_name(row),
            "url": (
                f"https://vk.com/{username}"
                if username
                else (f"https://vk.com/id{external_id}" if external_id else None)
            ),
            "city": row.get("city"),
            "metrics": {
                "followers_count": row.get("followers_count"),
                "verified": row.get("verified"),
            },
            "evidence": {},
        }

    @staticmethod
    def _video(row: Mapping[str, Any]) -> Candidate:
        video_id = _category_identity(row.get("id"))
        owner_id = _category_identity(row.get("owner_id"), signed=True)
        external_id = f"{owner_id}_{video_id}" if owner_id is not None and video_id is not None else None
        return {
            "platform": "vk",
            "kind": "video",
            "external_id": external_id,
            "name": row.get("title"),
            "url": f"https://vk.com/video{external_id}" if external_id else None,
            "city": None,
            "metrics": {
                "views": row.get("views"),
                "duration": row.get("duration"),
            },
            "evidence": {
                "owner_id": owner_id,
                "video_id": video_id,
            },
        }

    @staticmethod
    def _app(row: Mapping[str, Any]) -> Candidate:
        app_id = _category_identity(row.get("id"))
        screen_name = row.get("screen_name")
        return {
            "platform": "vk",
            "kind": "app",
            "external_id": str(app_id) if app_id is not None else None,
            "name": row.get("title"),
            "url": (
                f"https://vk.com/{screen_name}"
                if screen_name
                else (f"https://vk.com/app{app_id}" if app_id is not None else None)
            ),
            "city": None,
            "metrics": {
                "members_count": row.get("members_count"),
                "app_type": row.get("type"),
            },
            "evidence": {
                "app_id": app_id,
            },
        }

    @staticmethod
    def _market_item(row: Mapping[str, Any]) -> Candidate:
        item_id = _category_identity(row.get("id"))
        owner_id = _category_identity(row.get("owner_id"), signed=True)
        external_id = f"{owner_id}_{item_id}" if owner_id is not None and item_id is not None else None
        price = row.get("price") if isinstance(row.get("price"), Mapping) else {}
        amount = price.get("amount")
        try:
            price_value = int(amount) / 100 if amount is not None else None
        except (TypeError, ValueError):
            price_value = None
        currency = price.get("currency") if isinstance(price.get("currency"), Mapping) else {}
        return {
            "platform": "vk",
            "kind": "market_item",
            "external_id": external_id,
            "name": row.get("title"),
            "url": f"https://vk.com/market{owner_id}?w=product{external_id}" if external_id else None,
            "city": None,
            "metrics": {
                "price": price_value,
                "currency": currency.get("name"),
                "availability": row.get("availability"),
            },
            "evidence": {
                "owner_id": owner_id,
                "market_item_id": item_id,
            },
        }

    @staticmethod
    def _audio(row: Mapping[str, Any]) -> Candidate:
        audio_id = _category_identity(row.get("id"))
        owner_id = _category_identity(row.get("owner_id"), signed=True)
        external_id = f"{owner_id}_{audio_id}" if owner_id is not None and audio_id is not None else None
        artist = row.get("artist")
        title = row.get("title")
        name = f"{artist} — {title}" if artist and title else (title or artist)
        return {
            "platform": "vk",
            "kind": "audio",
            "external_id": external_id,
            "name": name,
            "url": f"https://vk.com/audio{external_id}" if external_id else None,
            "city": None,
            "metrics": {
                "duration": row.get("duration"),
            },
            "evidence": {
                "owner_id": owner_id,
                "audio_id": audio_id,
            },
        }

    @staticmethod
    def _community(row: Mapping[str, Any]) -> Candidate:
        external_id = row.get("external_id") or row.get("id")
        # VK community owner ids are negative. `groups.search` already returns
        # the negative form; `groups.getById` returns a positive id.
        if external_id is not None and str(external_id).lstrip("-").isdigit() and int(external_id) > 0:
            external_id = f"-{external_id}"
        city_raw = row.get("city")
        city_name = city_raw.get("title") if isinstance(city_raw, Mapping) else city_raw
        city_id = _as_int(city_raw.get("id")) if isinstance(city_raw, Mapping) else _as_int(row.get("city_id"))
        return {
            "platform": "vk",
            "kind": "community",
            "external_id": str(external_id) if external_id is not None else None,
            "name": row.get("name"),
            "url": f"https://vk.com/{row.get('screen_name')}" if row.get("screen_name") else None,
            "city": city_name,
            "city_id": city_id,
            "metrics": {
                "members_count": row.get("members_count"),
                "is_closed": row.get("is_closed"),
            },
            "evidence": {},
        }

    @staticmethod
    def _profile(row: Mapping[str, Any]) -> Profile:
        city_raw = row.get("city")
        city_name = city_raw.get("title") if isinstance(city_raw, Mapping) else city_raw
        city_id = _as_int(city_raw.get("id")) if isinstance(city_raw, Mapping) else _as_int(row.get("city_id"))
        return {
            "platform": "vk",
            "kind": "person",
            "external_id": str(row.get("id")) if row.get("id") is not None else None,
            "name": _profile_name(row),
            "screen_name": row.get("screen_name"),
            "city": city_name,
            "city_id": city_id,
            "followers_count": row.get("followers_count"),
            "verified": row.get("verified"),
        }

    @staticmethod
    def _raise_translated(error: Exception) -> None:
        if isinstance(error, CollectionProviderError):
            raise error
        text = str(error)
        if "1051" in text:
            raise CollectionProviderError(
                "credentials",
                "VK search is unavailable for the configured application profile (1051)",
            ) from error
        if isinstance(error, AuthorizationRequired):
            raise CollectionProviderError("credentials", str(error)) from error
        if isinstance(error, SourceRateLimited):
            raise CollectionProviderError("rate_limited", "VK rate limit did not clear", retryable=True) from error
        raise error


def _category_identity(value: Any, *, signed: bool = False) -> int | None:
    if isinstance(value, bool):
        return None
    # Never truncate a float or accept a composite/string identifier as an ID.
    if not isinstance(value, (int, str)):
        return None
    number = _as_int(value)
    return number if number is not None and (number != 0 if signed else number > 0) else None


def _raise_category_search_error(error: Exception) -> None:
    """Fixed operator-safe codes; provider text must not reach a surface/log."""
    if isinstance(error, CollectionProviderError):
        raise error
    if isinstance(error, SourceRateLimited):
        raise CollectionProviderError("rate_limited", "VK rate limit did not clear", retryable=True) from None
    text = str(error)
    code = re.search(r"(?:API|API error|Ошибка API)\s*\((\d+)\)", text, re.IGNORECASE)
    number = int(code.group(1)) if code else None
    if (
        isinstance(error, AuthorizationRequired)
        or number in {5, 1051}
        or text in {"vk_selected_authorization_error", "vk_selected_profile_error"}
    ):
        raise CollectionProviderError("credentials", "VK category credentials/profile are unavailable") from None
    if number in {7, 15, 200, 201, 203} or text in {"vk_selected_permission_error", "vk_selected_access_error"}:
        raise CollectionProviderError("permission", "VK category access is denied") from None
    raise CollectionProviderError("provider_error", "VK category search failed") from None


def _page_size(limit: int) -> int:
    if limit <= 0:
        raise ValueError("collection_limit_invalid")
    return min(int(limit), _PAGE_CEILING)


def _api_version(client: VKClient) -> str:
    from app.services.social.platform_config import require_platform_param

    return require_platform_param(client.platform, "api_version", default_kind="vk")


def _source_type(source: Any) -> SourceType:
    value = getattr(source, "source_type", SourceType.GROUP)
    if isinstance(value, SourceType):
        return value
    found = SourceType.get_by_value(str(value).lower())
    return found or SourceType.GROUP


def _owner_id(client: VKClient, source: Any, source_type: SourceType) -> int:
    raw = client._parse_owner_id(str(getattr(source, "external_id", "")), source_type)
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise CollectionProviderError("vk_owner_invalid", "VK source has no numeric owner id") from exc


def _post_owner_id(post: Mapping[str, Any]) -> int:
    value = post.get("owner_id")
    if value is None and post.get("external_id") and "_" in str(post["external_id"]):
        value = str(post["external_id"]).split("_", 1)[0]
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise CollectionProviderError("vk_post_owner_invalid", "post has no VK owner id") from exc


def _post_id(post: Mapping[str, Any]) -> int:
    value = post.get("post_id") or post.get("id")
    if value is None and post.get("external_id") and "_" in str(post["external_id"]):
        value = str(post["external_id"]).split("_", 1)[1]
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise CollectionProviderError("vk_post_id_invalid", "post has no VK post id") from exc


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _timestamp(value: Any) -> int | None:
    if value is None or value == "":
        return None
    parsed = universal_date_parser(value)
    if parsed is None:
        return None
    return to_unix_timestamp(parsed)


def _datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    return None


def _valid_candidates(rows: Iterable[Candidate]) -> list[Candidate]:
    return [row for row in rows if row.get("external_id")]


def _profile_name(row: Mapping[str, Any] | None) -> str | None:
    if not isinstance(row, Mapping):
        return None
    name = " ".join(str(part) for part in (row.get("first_name"), row.get("last_name")) if part)
    return name or row.get("name")


def _response_items(response: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    data = response.get("response") if isinstance(response, Mapping) else None
    if isinstance(data, Mapping):
        items = data.get("items") if isinstance(data.get("items"), list) else data.get("groups")
    else:
        items = data
    if isinstance(items, list):
        return [item for item in items if isinstance(item, Mapping)]
    return []
