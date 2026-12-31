"""Optional local profile fill after OAuth consent and verified account binding."""

import asyncio
import io
import re
import unicodedata
from functools import partial

import httpx
from PIL import Image, ImageOps
from sqlalchemy import select

from app.core.database import async_session_maker
from app.integrations.file_workspace.yandex_http import _encode_request, _request_once
from app.integrations.file_workspace.yandex_network import _connect_pinned, _resolve
from app.integrations.file_workspace.yandex_tls import _open_tls_to_ip
from app.models import SocialAuthBinding, User
from app.services.account.avatar import MAX_AVATAR_BYTES, validate_and_sanitize_avatar
from app.services.auth.google_portrait import download_google_portrait

_HOST = "avatars.yandex.net"
_ID = re.compile(r"[0-9]{1,32}(?:/[A-Za-z0-9_-]{1,128})?")


def profile_name(profile):
    """Prefer the public display choice, never infer a personal name from an email."""
    parts = [profile.get(key) for key in ("first_name", "last_name")]
    full = " ".join(value for value in parts if isinstance(value, str))
    for value in (profile.get("display_name"), profile.get("real_name"), full):
        if not isinstance(value, str):
            continue
        value = " ".join(value.split())
        value = "".join(c for c in value if not unicodedata.category(c).startswith("C"))
        if value and not any(c in value for c in "<>@") and any(c.isalnum() for c in value):
            return unicodedata.normalize("NFC", value)[:80].strip()
    return ""


def avatar_id(profile):
    value = profile.get("default_avatar_id")
    if profile.get("is_avatar_empty") is False and isinstance(value, str) and _ID.fullmatch(value):
        return value
    return None


async def _open():
    return await _connect_pinned(partial(_open_tls_to_ip, _server_hostname=_HOST), resolver=partial(_resolve, _HOST))


def _portrait(raw):
    # Re-encode one raster frame without provider metadata or additional payloads.
    if not raw.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"RIFF")):
        return None
    source = validate_and_sanitize_avatar(raw)
    if source.content_type not in {"image/jpeg", "image/png", "image/webp"}:
        return None
    with Image.open(io.BytesIO(source.data)) as image:
        frame = ImageOps.exif_transpose(image).convert("RGBA")
        frame.thumbnail((200, 200))
        frame.info.clear()
        output = io.BytesIO()
        frame.save(output, format="PNG")
    return validate_and_sanitize_avatar(output.getvalue())


async def download_portrait(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        return None
    return await _download_image(f"https://{_HOST}/get-yapic/{value}/islands-200", _open)


async def _download_image(url, opener):
    """One anonymous request after provider-specific URL and host validation."""
    try:
        request = httpx.Request(
            "GET",
            url,
            headers={"Accept-Encoding": "identity", "Connection": "close"},
        )
        async with asyncio.timeout(5):
            response = await _request_once(*_encode_request(request), opener, MAX_AVATAR_BYTES)
            if response.status_code == 200:
                return await asyncio.to_thread(_portrait, response._body)
    except Exception:
        # Optional metadata is never grounds to fail authentication. Do not log
        # private URLs, the portrait identifier, response bytes or parser errors.
        return None
    return None


async def fill_social_profile(user, identity) -> bool:
    """Return false if the binding was revoked while waiting outside the transaction."""
    name = identity.display_name if not user.display_name else ""
    photo = None
    yandex = identity.provider_id == "yandex"
    source = identity.avatar_id if yandex else identity.google_photo_url
    fetch = source and not user.avatar_import_blocked and user.avatar_data is None
    if fetch:
        photo = await download_portrait(source) if yandex else await download_google_portrait(source)
    if not name and not fetch:
        return True
    async with async_session_maker() as session, session.begin():
        current = await session.scalar(
            select(User)
            .join(SocialAuthBinding, SocialAuthBinding.user_id == User.id)
            .where(
                User.id == user.id,
                User.is_active.is_(True),
                User.role.has(codename="superuser") if not yandex else True,
                SocialAuthBinding.provider_id == identity.provider_id,
                SocialAuthBinding.provider_subject == identity.subject,
            )
            .with_for_update()
        )
        if not current:
            return False
        if name and current.display_name is None:
            current.display_name = name
        if photo and not current.avatar_import_blocked and current.avatar_data is None:
            current.avatar_data = photo.data
            current.avatar_content_type = photo.content_type
            current.avatar_etag = photo.etag
    return True
