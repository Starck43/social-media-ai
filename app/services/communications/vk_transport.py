"""Private, read-only VK API boundary. Never return the provider's raw messages."""

import asyncio
from datetime import datetime, timezone

import httpx

from app.integrations.catalog import VK
from app.services.communications.vk_history import MAX_VK_HISTORY_ITEMS, VKHistoryItem, VKHistoryUnavailable

_PAGE = 200
_MAX_REQUESTS = 24


def _require(condition):
    if not condition:
        raise VKHistoryUnavailable("vk_history_incomplete")


def _number(value, *, signed=False):
    _require(type(value) is int and 0 < (abs(value) if signed else value) < 2**53)
    return value


async def _call(client, token, method, **params):
    _require(method in {"users.get", "messages.getHistory", "messages.getConversations"})
    try:
        response = await client.post(
            f"{VK.api_base_url}/{method}", data={"access_token": token, "v": VK.api_version, **params}
        )
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError, RecursionError):
        raise VKHistoryUnavailable("vk_history_transport") from None
    _require(isinstance(body, dict))
    if "error" in body:
        error = body["error"]
        code = error.get("error_code") if isinstance(error, dict) else None
        if type(code) is int and code in (5, 7, 15, 1051):
            raise VKHistoryUnavailable(f"vk_history_denied_{code}_{method}")
        raise VKHistoryUnavailable("vk_history_provider")
    return body.get("response")


def _page(data, size):
    _require(isinstance(data, dict))
    count, items = data.get("count"), data.get("items")
    _require(type(count) is int and count >= 0 and isinstance(items, list))
    _require(len(items) == min(size, count) and all(isinstance(item, dict) for item in items))
    return count, items


async def _identity(client, token, account):
    users = await _call(client, token, "users.get")
    _require(isinstance(users, list) and len(users) == 1 and isinstance(users[0], dict))
    if _number(users[0].get("id")) != _number(account):
        raise VKHistoryUnavailable("vk_history_identity")


async def probe_history(token, account, *, recheck):
    """Check history on the caller's own dialog before requesting a single conversation."""
    async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
        await _identity(client, token, account)
        await recheck()
        _, items = _page(await _call(client, token, "messages.getHistory", peer_id=account, count=1), 1)
        if items:
            _require(_number(items[0].get("peer_id")) == account)
        await recheck()
        _page(await _call(client, token, "messages.getConversations", count=1, filter="all"), 1)


def _sent(item, peer):
    _require(isinstance(item, dict) and _number(item.get("peer_id"), signed=True) == peer)
    stamp = _number(item.get("date"))
    _require(stamp < 253402300800)
    return datetime.fromtimestamp(stamp, timezone.utc)


async def fetch_history(token, account, *, start, end, limit, recheck):
    """Read one bounded account window. Refuse truncation, changed heads and duplicate peers."""
    _require(0 < limit <= MAX_VK_HISTORY_ITEMS)
    rows = []
    peers = set()
    budget = _MAX_REQUESTS - 2
    async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
        await _identity(client, token, account)
        await recheck()
        count, dialogs = _page(
            await _call(client, token, "messages.getConversations", count=_PAGE, filter="all"), _PAGE
        )
        _require(count == len(dialogs))
        for dialog in dialogs:
            conversation = dialog.get("conversation")
            _require(isinstance(conversation, dict) and isinstance(conversation.get("peer"), dict))
            peer = _number(conversation["peer"].get("id"), signed=True)
            _require(peer not in peers)
            peers.add(peer)
            last = dialog.get("last_message")
            latest = _sent(last, peer)
            if start is not None and latest < start:
                continue
            _require(budget > 0)
            budget -= 1
            await asyncio.sleep(0.35)
            await recheck()
            total, items = _page(
                await _call(client, token, "messages.getHistory", peer_id=peer, count=_PAGE, rev=0), _PAGE
            )
            _require(
                items and _number(items[0].get("id")) == _number(last.get("id")) and _sent(items[0], peer) == latest
            )
            seen = set()
            previous = latest
            for item in items:
                sent = _sent(item, peer)
                identifier = _number(item.get("id"))
                _require(sent <= previous and identifier not in seen)
                previous = sent
                seen.add(identifier)
                if sent > end or (start is not None and sent < start):
                    continue
                out = item.get("out")
                _require(type(out) is int and out in (0, 1))
                through = conversation.get("out_read" if out else "in_read")
                _require(type(through) is int and through >= 0 and len(rows) < limit)
                rows.append(
                    VKHistoryItem(
                        peer,
                        identifier,
                        _number(item.get("from_id"), signed=True),
                        sent,
                        bool(out),
                        identifier <= through,
                    )
                )
            _require(total == len(items) or (start is not None and previous < start))
    return rows
