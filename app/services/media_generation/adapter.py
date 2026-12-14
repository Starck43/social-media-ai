"""Deterministic fixture adapter and fail-closed live-provider guard (P22-T95).

The fixture adapter runs completely offline, performs zero network I/O, incurs
zero charge, and emits valid PNG bytes verified by `chat_attachments` magic-byte
and dimension checks. Live/paid providers remain strictly blocked behind a
separate activation and approval gate.
"""

from __future__ import annotations

import hashlib
import struct
import zlib
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from app.services.media_generation.contracts import (
    ASPECT_RATIO_DIMENSIONS,
    ImageDraftDisabledError,
    ImageDraftProviderError,
    ShapedImageBrief,
)


@dataclass(frozen=True)
class AdapterOutput:
    raw_bytes: bytes
    mime_type: str
    width: int
    height: int
    provider_mode: str
    model_identifier: str
    charged_usd: Decimal = Decimal("0")


class ImageGenerationAdapter(Protocol):
    provider_mode: str
    is_available: bool

    async def generate(
        self,
        *,
        tenant_id: int,
        model_identifier: str,
        aspect_ratio: str,
        brief: ShapedImageBrief,
    ) -> AdapterOutput: ...


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)


def build_deterministic_png(width: int, height: int, seed_digest: bytes) -> bytes:
    """Build a valid, deterministic RGB PNG from a SHA-256 seed using stdlib only."""
    if width <= 0 or height <= 0 or width > 2048 or height > 2048:
        raise ImageDraftProviderError("invalid_fixture_dimensions")

    base_r, base_g, base_b = seed_digest[0], seed_digest[1], seed_digest[2]
    accent_r, accent_g, accent_b = seed_digest[3], seed_digest[4], seed_digest[5]
    stripe = max(8, (seed_digest[6] % 32) + 8)

    rows = bytearray()
    for y in range(height):
        rows.append(0)  # PNG filter type 0 (None)
        band = (y // stripe) % 2 == 0
        r = (base_r + (y * 17 // max(1, height))) & 0xFF
        g = (base_g + (y * 29 // max(1, height))) & 0xFF
        b = (base_b + (y * 43 // max(1, height))) & 0xFF
        pixel_a = bytes((r, g, b))
        pixel_b = bytes((accent_r, accent_g, accent_b))
        if band:
            half = width // 2
            rows.extend(pixel_a * half)
            rows.extend(pixel_b * (width - half))
        else:
            rows.extend(pixel_a * width)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    compressed = zlib.compress(bytes(rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", compressed) + _png_chunk(b"IEND", b"")


class FixtureImageGenerationAdapter:
    """Offline, zero-charge deterministic PNG fixture adapter."""

    provider_mode = "fixture"

    def __init__(
        self,
        *,
        available: bool = True,
        fail_with_code: str | None = None,
        dimension_divisor: int = 8,
    ) -> None:
        self.is_available = bool(available)
        self._fail_with_code = fail_with_code
        self._dimension_divisor = max(1, int(dimension_divisor))

    async def generate(
        self,
        *,
        tenant_id: int,
        model_identifier: str,
        aspect_ratio: str,
        brief: ShapedImageBrief,
    ) -> AdapterOutput:
        if not self.is_available:
            raise ImageDraftProviderError("provider_unavailable", "Image fixture provider is unavailable.")
        if self._fail_with_code:
            raise ImageDraftProviderError(self._fail_with_code, "Image provider failed during fixture generation.")

        full_w, full_h = ASPECT_RATIO_DIMENSIONS[aspect_ratio]
        width = max(16, full_w // self._dimension_divisor)
        height = max(16, full_h // self._dimension_divisor)
        seed = hashlib.sha256(
            f"p22-t95:{tenant_id}:{model_identifier}:{aspect_ratio}:{brief.brief_sha256}".encode("utf-8")
        ).digest()
        png_bytes = build_deterministic_png(width, height, seed)
        return AdapterOutput(
            raw_bytes=png_bytes,
            mime_type="image/png",
            width=width,
            height=height,
            provider_mode=self.provider_mode,
            model_identifier=model_identifier,
            charged_usd=Decimal("0"),
        )


class LiveProviderBlockedAdapter:
    """Explicit fail-closed guard for unactivated live/paid image providers."""

    provider_mode = "live"
    is_available = False

    async def generate(
        self,
        *,
        tenant_id: int,
        model_identifier: str,
        aspect_ratio: str,
        brief: ShapedImageBrief,
    ) -> AdapterOutput:
        raise ImageDraftDisabledError(
            "live_provider_not_activated",
            "Live or paid image generation requires separate activation and approval.",
        )
