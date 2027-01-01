"""Read Gmail profile/headers only, using the fixed Gmail REST API v1.

https://developers.google.com/workspace/gmail/api/reference/rest/v1/users/getProfile
https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/list
https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/get
"""

import asyncio
import json
import re
from dataclasses import dataclass

import httpx

GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.metadata"
_ENDPOINT = "https://gmail.googleapis.com/gmail/v1/users/me/"
_METADATA_HEADERS = ("From", "Subject", "Date")
_MAX_MESSAGES = 50
_MAX_RESPONSE = 64 * 1024
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}", re.ASCII)
_TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{1,4096}", re.ASCII)
_EMAIL = re.compile(r"[^\s@\x00-\x1f\x7f]+@[^\s@\x00-\x1f\x7f]+\.[^\s@\x00-\x1f\x7f]+")
_SPACE = re.compile(r"[\s\x00-\x1f\x7f]+")


class GmailAPIError(RuntimeError):
    """A stable code only; never expose Google's response body or a request secret."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class GmailMessageHeaders:
    message_id: str
    thread_id: str
    from_header: str
    subject: str
    date: str


def _email(value: object) -> str:
    if not isinstance(value, str):
        raise GmailAPIError("gmail_invalid_email")
    value = value.strip().casefold()
    if len(value) > 254 or _EMAIL.fullmatch(value) is None:
        raise GmailAPIError("gmail_invalid_email")
    return value


def _id(value: object) -> str:
    if not isinstance(value, str) or _ID.fullmatch(value) is None:
        raise GmailAPIError("gmail_invalid_response")
    return value


def _client(access_token: str) -> httpx.AsyncClient:
    if not isinstance(access_token, str) or _TOKEN.fullmatch(access_token) is None:
        raise GmailAPIError("gmail_invalid_token")
    return httpx.AsyncClient(
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        },
        timeout=httpx.Timeout(8.0, connect=4.0),
        follow_redirects=False,
        trust_env=False,
    )


def _disabled(body: bytearray) -> bool:
    """Recognize only Google's service switch, never return upstream text."""
    try:
        error = json.loads(body).get("error", {})
        return any(
            isinstance(item, dict) and item.get("reason") == reason
            for key, reason in (("details", "SERVICE_DISABLED"), ("errors", "accessNotConfigured"))
            for item in error.get(key, [])
        )
    except (AttributeError, ValueError, TypeError, RecursionError):
        return False


async def _get(client: httpx.AsyncClient, suffix: str, params) -> dict:
    try:
        async with client.stream("GET", _ENDPOINT + suffix, params=params) as response:
            if response.status_code == 401:
                raise GmailAPIError("gmail_reauth_required")
            if response.status_code == 429:
                raise GmailAPIError("gmail_rate_limited")
            if response.status_code not in (200, 403):
                raise GmailAPIError("gmail_unavailable")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise GmailAPIError("gmail_invalid_response")
            body = bytearray()
            async for chunk in response.aiter_bytes(8192):
                if len(body) + len(chunk) > _MAX_RESPONSE:
                    raise GmailAPIError("gmail_invalid_response")
                body.extend(chunk)
            if response.status_code == 403:
                raise GmailAPIError("gmail_api_disabled" if _disabled(body) else "gmail_access_denied")
    except httpx.HTTPError:
        raise GmailAPIError("gmail_unavailable") from None
    try:
        value = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        raise GmailAPIError("gmail_invalid_response") from None
    if not isinstance(value, dict):
        raise GmailAPIError("gmail_invalid_response")
    return value


async def _profile(client: httpx.AsyncClient) -> str:
    profile = await _get(client, "profile", {"fields": "emailAddress"})
    return _email(profile.get("emailAddress"))


async def verify_gmail_account(access_token: str) -> str:
    """Return the normalized address reported by Gmail for this access token."""
    try:
        async with asyncio.timeout(10), _client(access_token) as client:
            return await _profile(client)
    except TimeoutError:
        raise GmailAPIError("gmail_unavailable") from None


def _message(data: dict, message_id: str, thread_id: str) -> GmailMessageHeaders:
    if data.get("id") != message_id or data.get("threadId") != thread_id:
        raise GmailAPIError("gmail_invalid_response")
    payload = data.get("payload")
    if not isinstance(payload, dict):
        raise GmailAPIError("gmail_invalid_response")
    headers = payload.get("headers", [])
    if not isinstance(headers, list) or len(headers) > 100:
        raise GmailAPIError("gmail_invalid_response")
    kept: dict[str, str] = {}
    names = {name.lower() for name in _METADATA_HEADERS}
    for item in headers:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise GmailAPIError("gmail_invalid_response")
        name = item["name"].lower()
        if name in names and name not in kept:
            value = item.get("value")
            if not isinstance(value, str):
                raise GmailAPIError("gmail_invalid_response")
            kept[name] = _SPACE.sub(" ", value).strip()[:2048]
    return GmailMessageHeaders(
        message_id=message_id,
        thread_id=thread_id,
        from_header=kept.get("from", ""),
        subject=kept.get("subject", ""),
        date=kept.get("date", ""),
    )


async def read_gmail_headers(
    access_token: str, *, expected_email: str, limit: int = 20
) -> tuple[GmailMessageHeaders, ...]:
    """Read at most one page of Inbox metadata for the exact authorized mailbox."""
    email = _email(expected_email)
    if type(limit) is not int or not 1 <= limit <= _MAX_MESSAGES:
        raise GmailAPIError("gmail_invalid_limit")
    try:
        async with asyncio.timeout(30), _client(access_token) as client:
            if await _profile(client) != email:
                raise GmailAPIError("gmail_account_mismatch")
            page = await _get(
                client,
                "messages",
                {"labelIds": "INBOX", "maxResults": limit, "fields": "messages(id,threadId)"},
            )
            items = page.get("messages", [])
            if not isinstance(items, list) or len(items) > limit:
                raise GmailAPIError("gmail_invalid_response")
            ids: dict[str, str] = {}
            for item in items:
                if not isinstance(item, dict):
                    raise GmailAPIError("gmail_invalid_response")
                message_id = _id(item.get("id"))
                thread_id = _id(item.get("threadId"))
                if message_id in ids and ids[message_id] != thread_id:
                    raise GmailAPIError("gmail_invalid_response")
                ids[message_id] = thread_id
            params = [
                ("format", "metadata"),
                ("fields", "id,threadId,payload(headers(name,value))"),
                *(("metadataHeaders", name) for name in _METADATA_HEADERS),
            ]
            result = []
            for message_id, thread_id in ids.items():
                meta = await _get(client, "messages/" + message_id, params)
                result.append(_message(meta, message_id, thread_id))
            return tuple(result)
    except TimeoutError:
        raise GmailAPIError("gmail_unavailable") from None
