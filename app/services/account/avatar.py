"""Validate raster images and strictly sanitize SVG uploads for user account portraits.

Security invariants:
- Never trust client-supplied MIME types or filenames; inspect magic bytes or parse XML strictly.
- Bound payload size before parsing (`MAX_AVATAR_BYTES = 512 KiB`).
- For SVG: reject DOCTYPE/ENTITY/XML-stylesheet, strip all scripting/foreignObject/external
  references/event handlers, keep only an explicit allowlist of static vector elements and
  attributes, and re-serialize clean UTF-8 XML.
- Always serve with `X-Content-Type-Options: nosniff` and `Content-Security-Policy: default-src 'none'; sandbox`.
"""

from __future__ import annotations

import hashlib
import io
import re
import struct
import warnings
from dataclasses import dataclass
from xml.etree import ElementTree as ET

from PIL import Image, UnidentifiedImageError

MAX_AVATAR_BYTES = 512 * 1024  # 512 KiB
MAX_SVG_ELEMENTS = 1000
MAX_SVG_DEPTH = 32
MAX_SVG_USE_ELEMENTS = 20
MAX_SVG_RENDER_NODES = 5000
MAX_RASTER_DIMENSION = 2048
MAX_RASTER_TOTAL_PIXELS = 8_000_000
MAX_RASTER_FRAMES = 64

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"

_ALLOWED_SVG_TAGS = frozenset(
    {
        "svg",
        "g",
        "defs",
        "title",
        "desc",
        "path",
        "circle",
        "ellipse",
        "rect",
        "line",
        "polyline",
        "polygon",
        "lineargradient",
        "radialgradient",
        "stop",
        "clippath",
        "mask",
        "pattern",
        "symbol",
        "use",
        "text",
        "tspan",
    }
)

_CANONICAL_TAG_CASE = {
    "lineargradient": "linearGradient",
    "radialgradient": "radialGradient",
    "clippath": "clipPath",
}

_ALLOWED_SVG_ATTRS = frozenset(
    {
        "id",
        "viewbox",
        "width",
        "height",
        "x",
        "y",
        "x1",
        "y1",
        "x2",
        "y2",
        "cx",
        "cy",
        "r",
        "rx",
        "ry",
        "d",
        "points",
        "fill",
        "fill-opacity",
        "fill-rule",
        "stroke",
        "stroke-width",
        "stroke-opacity",
        "stroke-linecap",
        "stroke-linejoin",
        "stroke-dasharray",
        "stroke-dashoffset",
        "stroke-miterlimit",
        "opacity",
        "transform",
        "preserveaspectratio",
        "offset",
        "stop-color",
        "stop-opacity",
        "gradientunits",
        "gradienttransform",
        "spreadmethod",
        "clip-path",
        "clip-rule",
        "mask",
        "font-family",
        "font-size",
        "font-weight",
        "font-style",
        "text-anchor",
        "dominant-baseline",
        "letter-spacing",
        "dx",
        "dy",
        "rotate",
        "version",
        "style",
        "display",
        "href",
    }
)

_CANONICAL_ATTR_CASE = {
    "viewbox": "viewBox",
    "preserveaspectratio": "preserveAspectRatio",
    "gradientunits": "gradientUnits",
    "gradienttransform": "gradientTransform",
    "spreadmethod": "spreadMethod",
}

_ALLOWED_STYLE_PROPS = frozenset(
    {
        "fill",
        "fill-opacity",
        "fill-rule",
        "stroke",
        "stroke-width",
        "stroke-opacity",
        "stroke-linecap",
        "stroke-linejoin",
        "opacity",
        "stop-color",
        "stop-opacity",
        "font-size",
        "font-weight",
        "font-family",
        "text-anchor",
        "display",
    }
)

_LOCAL_FRAGMENT_RE = re.compile(r"^#[A-Za-z_][A-Za-z0-9_.:-]{0,63}$")
_SAFE_URL_REF_RE = re.compile(r"^url\(#([A-Za-z_][A-Za-z0-9_.:-]{0,63})\)$")
_FORBIDDEN_VALUE_RE = re.compile(
    r"(javascript:|vbscript:|data:|expression\s*\(|@import|https?://|//|\\)", re.IGNORECASE
)
_FORBIDDEN_RAW_SVG_RE = re.compile(rb"<!\s*(doctype|entity)|<\?\s*xml-stylesheet", re.IGNORECASE)


class AvatarValidationError(ValueError):
    """Value-safe error code raised on invalid or unsafe avatar uploads."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ValidatedAvatar:
    data: bytes
    content_type: str
    etag: str


def _detect_raster_mime(raw: bytes) -> str | None:
    if len(raw) >= 8 and raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(raw) >= 3 and raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(raw) >= 6 and raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if len(raw) >= 12 and raw[4:8] == b"ftyp" and raw[8:12] in (b"avif", b"avis", b"mif1"):
        return "image/avif"
    if len(raw) >= 2 and raw[:2] == b"BM":
        return "image/bmp"
    if len(raw) >= 4 and raw[:4] == b"\x00\x00\x01\x00":
        return "image/x-icon"
    return None


_RASTER_FORMATS = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "GIF": "image/gif",
    "WEBP": "image/webp",
    "AVIF": "image/avif",
    "BMP": "image/bmp",
    "ICO": "image/x-icon",
}


def _validate_ico(payload: bytes) -> None:
    """Validate each self-contained icon variant before retaining the container."""
    if len(payload) < 6:
        raise AvatarValidationError("invalid_image")
    count = struct.unpack_from("<H", payload, 4)[0]
    if not 1 <= count <= MAX_RASTER_FRAMES:
        raise AvatarValidationError("image_too_large" if count else "invalid_image")
    directory_end = 6 + 16 * count
    if directory_end > len(payload):
        raise AvatarValidationError("invalid_image")
    pixels = 0
    for idx in range(count):
        offset = 6 + 16 * idx
        width, height, colors, reserved, planes, bpp, size, start = struct.unpack_from("<BBBBHHII", payload, offset)
        dimensions = (width or 256, height or 256)
        pixels += dimensions[0] * dimensions[1]
        if pixels > MAX_RASTER_TOTAL_PIXELS:
            raise AvatarValidationError("image_too_large")
        if size < 12 or start < directory_end or start + size > len(payload):
            raise AvatarValidationError("invalid_image")
        frame = payload[start : start + size]
        # Check the actual embedded dimensions before the ICO plugin may decode
        # a bitmap mask or raster. Directory dimensions alone are untrusted.
        if frame.startswith(b"\x89PNG\r\n\x1a\n"):
            if len(frame) < 24 or frame[12:16] != b"IHDR":
                raise AvatarValidationError("invalid_image")
            actual = struct.unpack_from(">II", frame, 16)
        else:
            header_size = struct.unpack_from("<I", frame)[0]
            if header_size == 12:
                w, full_h = struct.unpack_from("<HH", frame, 4)
            elif 40 <= header_size <= len(frame):
                w, full_h = struct.unpack_from("<ii", frame, 4)
            else:
                raise AvatarValidationError("invalid_image")
            if full_h % 2:
                raise AvatarValidationError("invalid_image")
            actual = (w, abs(full_h) // 2)
        if actual != dimensions:
            raise AvatarValidationError("invalid_image")
        # Open a single entry rather than selecting by size: two entries may
        # share dimensions, and other frame bytes cannot satisfy this decoder.
        standalone = (
            payload[:4]
            + struct.pack("<H", 1)
            + struct.pack("<BBBBHHII", width, height, colors, reserved, planes, bpp, size, 22)
            + frame
        )
        with Image.open(io.BytesIO(standalone), formats=["ICO"]) as image:
            if image.size != dimensions:
                raise AvatarValidationError("invalid_image")
            image.load()


def _validate_raster(payload: bytes, mime: str) -> None:
    """Bound actual decoding, not just the compressed byte count or magic bytes."""

    def check_dimensions(image: Image.Image) -> int:
        width, height = image.size
        if not (1 <= width <= MAX_RASTER_DIMENSION and 1 <= height <= MAX_RASTER_DIMENSION):
            raise AvatarValidationError("image_too_large")
        return width * height

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            if mime == "image/x-icon":
                _validate_ico(payload)
                return
            with Image.open(io.BytesIO(payload), formats=list(_RASTER_FORMATS)) as image:
                if _RASTER_FORMATS.get(image.format or "") != mime:
                    raise AvatarValidationError("invalid_image")
                check_dimensions(image)
                image.verify()
            with Image.open(io.BytesIO(payload), formats=list(_RASTER_FORMATS)) as image:
                pixels = 0
                frame_count = getattr(image, "n_frames", 1)
                if not 1 <= frame_count <= MAX_RASTER_FRAMES:
                    raise AvatarValidationError("image_too_large")
                for frame in range(frame_count):
                    image.seek(frame)
                    pixels += check_dimensions(image)
                    if pixels > MAX_RASTER_TOTAL_PIXELS:
                        raise AvatarValidationError("image_too_large")
                    image.load()
    except AvatarValidationError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise AvatarValidationError("image_too_large") from None
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, EOFError, OverflowError, struct.error):
        raise AvatarValidationError("invalid_image") from None


def _local_name(tag: str) -> tuple[str | None, str]:
    if tag.startswith("{") and "}" in tag:
        ns, _, local = tag[1:].partition("}")
        return ns, local
    return None, tag


def _sanitize_style(value: str) -> str:
    if _FORBIDDEN_VALUE_RE.search(value):
        return ""
    safe_parts: list[str] = []
    for chunk in value.split(";"):
        if ":" not in chunk:
            continue
        prop, _, val = chunk.partition(":")
        prop_clean = prop.strip().lower()
        val_clean = val.strip()
        if prop_clean not in _ALLOWED_STYLE_PROPS or not val_clean or len(val_clean) > 128:
            continue
        if "url(" in val_clean.lower():
            if not _SAFE_URL_REF_RE.fullmatch(val_clean):
                continue
        if _FORBIDDEN_VALUE_RE.search(val_clean):
            continue
        safe_parts.append(f"{prop_clean}:{val_clean}")
    return ";".join(safe_parts)


def _sanitize_attr_value(attr_lower: str, value: str) -> str | None:
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 16384:
        return None
    if attr_lower == "href":
        return cleaned if _LOCAL_FRAGMENT_RE.fullmatch(cleaned) else None
    if attr_lower == "style":
        styled = _sanitize_style(cleaned)
        return styled or None
    if "url(" in cleaned.lower():
        if not _SAFE_URL_REF_RE.fullmatch(cleaned):
            return None
        return cleaned
    if _FORBIDDEN_VALUE_RE.search(cleaned):
        return None
    return cleaned


def _check_reference_budget(root: ET.Element) -> None:
    """Bound the expanded vector graph, including repeated local references."""
    index: dict[str, ET.Element] = {}
    for node in root.iter():
        key = node.get("id")
        if key:
            if key in index:
                raise AvatarValidationError("invalid_svg")
            index[key] = node
    memo: dict[ET.Element, int] = {}
    visiting: set[ET.Element] = set()

    def cost(node: ET.Element, depth: int) -> int:
        if depth > 64 or node in visiting:
            raise AvatarValidationError("svg_too_complex")
        if node in memo:
            return memo[node]
        visiting.add(node)
        total = 1
        refs = []
        for attr, value in node.attrib.items():
            if attr == "href" and _LOCAL_FRAGMENT_RE.fullmatch(value):
                refs.append(value[1:])
            else:
                match = _SAFE_URL_REF_RE.fullmatch(value)
                if match:
                    refs.append(match[1])
        for target in (*node, *(index[ref] for ref in refs if ref in index)):
            total += cost(target, depth + 1)
            if total > MAX_SVG_RENDER_NODES:
                raise AvatarValidationError("svg_too_complex")
        visiting.remove(node)
        memo[node] = total
        return total

    cost(root, 0)


def sanitize_svg(raw: bytes) -> bytes:
    """Parse and rebuild an SVG document using a strict static-vector allowlist."""
    if not raw or len(raw) > MAX_AVATAR_BYTES:
        raise AvatarValidationError("file_too_large")
    if b"\x00" in raw or _FORBIDDEN_RAW_SVG_RE.search(raw):
        raise AvatarValidationError("unsafe_svg")
    try:
        text = raw.decode("utf-8").lstrip("\ufeff").strip()
    except UnicodeDecodeError as exc:
        raise AvatarValidationError("invalid_svg") from exc
    if not text.startswith("<"):
        raise AvatarValidationError("invalid_svg")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise AvatarValidationError("invalid_svg") from exc

    root_ns, root_local = _local_name(root.tag)
    if root_local.lower() != "svg" or root_ns not in (None, SVG_NS):
        raise AvatarValidationError("invalid_svg")

    count = 0
    use_count = 0

    def _clone(node: ET.Element, depth: int) -> ET.Element | None:
        nonlocal count, use_count
        if depth > MAX_SVG_DEPTH:
            raise AvatarValidationError("svg_too_complex")
        ns, local = _local_name(node.tag)
        local_lower = local.lower()
        if local_lower not in _ALLOWED_SVG_TAGS or ns not in (None, SVG_NS):
            return None
        count += 1
        if count > MAX_SVG_ELEMENTS:
            raise AvatarValidationError("svg_too_complex")
        if local_lower == "use":
            use_count += 1
            if use_count > MAX_SVG_USE_ELEMENTS:
                raise AvatarValidationError("svg_too_complex")
        out_tag = _CANONICAL_TAG_CASE.get(local_lower, local_lower)
        out = ET.Element(out_tag)
        for raw_key, raw_val in node.attrib.items():
            attr_ns, attr_local = _local_name(raw_key)
            attr_lower = attr_local.lower()
            if attr_lower.startswith("on"):
                continue
            if attr_ns not in (None, SVG_NS, XLINK_NS):
                continue
            if attr_ns == XLINK_NS and attr_lower != "href":
                continue
            if attr_lower not in _ALLOWED_SVG_ATTRS:
                continue
            safe_val = _sanitize_attr_value(attr_lower, raw_val)
            if safe_val is None:
                continue
            out_attr = _CANONICAL_ATTR_CASE.get(attr_lower, attr_lower)
            out.set(out_attr, safe_val)
        # Flatten allowed CSS declarations to presentation attributes, retaining priority.
        style = out.attrib.pop("style", "")
        for declaration in style.split(";"):
            if ":" in declaration:
                name, value = declaration.split(":", 1)
                out.set(name, value)
        if local_lower in {"text", "tspan", "title", "desc"} and node.text:
            out.text = node.text[:500]
        for child in node:
            cloned_child = _clone(child, depth + 1)
            if cloned_child is not None:
                out.append(cloned_child)
        return out

    clean_root = _clone(root, 0)
    if clean_root is None:
        raise AvatarValidationError("invalid_svg")
    _check_reference_budget(clean_root)
    clean_root.set("xmlns", SVG_NS)
    if "viewBox" not in clean_root.attrib and not ("width" in clean_root.attrib and "height" in clean_root.attrib):
        clean_root.set("viewBox", "0 0 128 128")
    serialized = ET.tostring(clean_root, encoding="utf-8", xml_declaration=False)
    if len(serialized) > MAX_AVATAR_BYTES:
        raise AvatarValidationError("file_too_large")
    return serialized


def validate_and_sanitize_avatar(raw: bytes) -> ValidatedAvatar:
    """Validate uploaded avatar bytes (any supported raster image or SVG)."""
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise AvatarValidationError("empty_file")
    payload = bytes(raw)
    if len(payload) > MAX_AVATAR_BYTES:
        raise AvatarValidationError("file_too_large")

    mime = _detect_raster_mime(payload)
    if mime is not None:
        _validate_raster(payload, mime)
        etag = hashlib.sha256(payload).hexdigest()[:16]
        return ValidatedAvatar(data=payload, content_type=mime, etag=etag)

    # Check if SVG (starts with optional BOM/whitespace + <svg or <?xml)
    head = payload[:512].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if head.startswith(b"<svg") or (
        head.startswith((b"<?xml", b"<!--", b"<!doctype")) and b"<svg" in payload[:2048].lower()
    ):
        clean_svg = sanitize_svg(payload)
        etag = hashlib.sha256(clean_svg).hexdigest()[:16]
        return ValidatedAvatar(data=clean_svg, content_type="image/svg+xml", etag=etag)

    raise AvatarValidationError("unsupported_format")


def avatar_response_headers(content_type: str, etag: str) -> dict[str, str]:
    """Security headers preventing script execution or MIME sniffing on served avatars."""
    csp = "default-src 'none'; sandbox"
    return {
        "Content-Type": content_type,
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": csp,
        "Cache-Control": "private, no-store",
        "Vary": "Cookie",
        "ETag": f'"{etag}"',
    }
