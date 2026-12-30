"""Optional Google OIDC portrait, fetched without account credentials."""

import re
from functools import partial

from app.integrations.file_workspace.yandex_network import _connect_pinned, _resolve
from app.integrations.file_workspace.yandex_tls import _open_tls_to_ip
from app.services.account.avatar import ValidatedAvatar

_HOST = "lh3.googleusercontent.com"
# Accept only Google profile photo paths, including the standard size/crop suffix.
_PHOTO = re.compile(
    rf"https://{re.escape(_HOST)}/a-?/[A-Za-z0-9_-]{{1,512}}(?:=s[0-9]{{1,4}}(?:-[A-Za-z0-9-]{{1,64}})?)?"
)


def google_photo_url(profile: dict) -> str | None:
    value = profile.get("picture")
    return value if isinstance(value, str) and _PHOTO.fullmatch(value) else None


async def _open():
    return await _connect_pinned(partial(_open_tls_to_ip, _server_hostname=_HOST), resolver=partial(_resolve, _HOST))


async def download_google_portrait(url: str) -> ValidatedAvatar | None:
    from app.services.auth.yandex_profile import _download_image

    if not isinstance(url, str) or not _PHOTO.fullmatch(url):
        return None
    return await _download_image(url, _open)
