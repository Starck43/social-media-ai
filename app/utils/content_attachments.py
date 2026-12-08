"""Minimal staged media snapshots; no downloads, secrets or provider bodies.

None means absent/malformed/legacy-unknown; [] means explicitly no attachments.
Only type + a conservative HTTPS reference survive. Rejected references keep
an image/video placeholder with url=None, so missing media is not called empty.
This is syntax validation, not DNS/reachability or provider-media acceptance.

A reference must be a bare URL except on the provider media CDNs listed in
`_PROVIDER_MEDIA_HOSTS`: their photo/video links always carry a query string
(`?quality=…&cs=…&u=<opaque access key>`) and it is that query which makes the
file fetchable, so it is preserved there and nowhere else (P8-T52, owner choice B).
"""

from __future__ import annotations

import ipaddress
from typing import Any
from urllib.parse import urlsplit

_MEDIA_TYPES = {
    "photo": "image",
    "image": "image",
    "video": "video",
    "video_file": "video",
    "audio": "audio",
    "audio_message": "audio",
    "voice": "audio",
}
_UNSUPPORTED_ATTACHMENT = "unsupported_attachment"
_MISSING_MEDIA_URL = "missing_media_url"


def canonical_attachment_type(value: Any) -> str:
    """The staging/classification vocabulary; unrecognized is never no media."""
    return _MEDIA_TYPES.get(value.lower(), "unknown") if type(value) is str else "unknown"


def attachment_coverage_reason(attachment: Any) -> str | None:
    """Static local reason only; never copy unsupported bodies or private URLs."""
    if type(attachment) is not dict or canonical_attachment_type(attachment.get("type")) == "unknown":
        return _UNSUPPORTED_ATTACHMENT
    if not attachment.get("url"):
        return _MISSING_MEDIA_URL
    return None


def _is_public_host(host: str | None) -> bool:
    if not host:
        return False
    cleaned = host.rstrip(".").lower()
    if not cleaned or cleaned == "api.telegram.org" or cleaned == "localhost":
        return False
    if cleaned.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        address = ipaddress.ip_address(cleaned)
    except ValueError:
        return "." in cleaned
    return bool(address.is_global)


def safe_permalink_url(value: Any) -> str | None:
    """Validate a public HTTP(S) post permalink without resolving or fetching it."""
    if (
        type(value) is not str
        or not value
        or len(value) > 2048
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
        or "\\" in value
    ):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or parsed.password:
            return None
        parsed.port
        if not _is_public_host(parsed.hostname):
            return None
    except ValueError:
        return None
    return value


# Provider media CDNs whose links are only usable with their query string.
# Deliberately not `vk.com`: that host serves pages, not media files.
_PROVIDER_MEDIA_HOSTS = ("userapi.com", "vkuser.net")


def _is_provider_media_host(host: str | None) -> bool:
    if not host:
        return False
    cleaned = host.rstrip(".").lower()
    return any(cleaned == suffix or cleaned.endswith("." + suffix) for suffix in _PROVIDER_MEDIA_HOSTS)


def _staged_media_url(value: Any) -> str | None:
    if (
        type(value) is not str
        or not value
        or len(value) > 2048
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
        or "\\" in value
    ):
        return None
    try:
        parsed = urlsplit(value)
        host = parsed.hostname.rstrip(".") if parsed.hostname else None
        if (
            parsed.scheme != "https"
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or (parsed.query and not _is_provider_media_host(host))
            or parsed.fragment
            or parsed.port not in (None, 443)
        ):
            return None
        if not _is_public_host(host):
            return None
    except ValueError:
        return None
    return value


def normalize_attachments(value: Any) -> list[dict[str, str | None]] | None:
    """Copy an allowlisted snapshot without conflating unknown with no media.

    `url` is a direct media file only: it is what a media stage may fetch. A
    video keeps its still frame under `poster` and its provider page under
    `page`; an audio reference keeps its page there too. A page is a link for
    the card, never a media body, so it is never written into `url`.
    """
    if type(value) is not list:
        return None
    result = []
    for entry in value:
        media_type = entry.get("type") if type(entry) is dict else None
        media_type = canonical_attachment_type(media_type)
        url = _staged_media_url(entry.get("url")) if type(entry) is dict and media_type != "unknown" else None
        snapshot: dict[str, str | None] = {"type": media_type, "url": url}
        if type(entry) is dict:
            if media_type == "video":
                poster = _staged_media_url(entry.get("poster"))
                if poster:
                    snapshot["poster"] = poster
            if media_type in ("video", "audio"):
                page = _staged_media_url(entry.get("page"))
                if page:
                    snapshot["page"] = page
        result.append(snapshot)
    return result


def normalize_post_media_evidence(value: Any) -> tuple[list[dict[str, str | None]], list[str]]:
    """Build per-post media evidence entries and deduplicated HTTPS media URLs."""
    normalized = normalize_attachments(value)
    if not normalized:
        return [], []
    items: list[dict[str, str | None]] = []
    urls: list[str] = []
    seen_urls: set[str] = set()
    for entry in normalized:
        media_type = entry["type"] or "unknown"
        url = entry.get("url")
        if url:
            if url in seen_urls:
                continue
            seen_urls.add(url)
            urls.append(url)
            items.append({"type": media_type, "url": url, "status": "available"})
        else:
            status = attachment_coverage_reason(entry) or _MISSING_MEDIA_URL
            items.append({"type": media_type, "url": None, "status": status})
    return items, urls
