"""Keyless Exa hosted MCP. Fixed tool, no session, no retries or redirects."""

import json
import re

import httpx

from .contracts import WebResearchRefusal

ENDPOINT = "https://mcp.exa.ai/mcp"
MAX_BYTES = 1_000_000


def parse_results(body: bytes, limit: int) -> list[dict[str, str]]:
    text = body.decode("utf-8").strip()
    if not text.startswith("{"):
        text = next((line[5:].strip() for line in text.splitlines() if line.startswith("data:")), "")
    message = json.loads(text)
    result = message.get("result", {})
    if message.get("id") != 1 or result.get("isError") or "error" in message:
        raise WebResearchRefusal("provider_unavailable")
    rows = []
    for item in result["content"]:
        if item.get("type") != "text":
            continue
        # One text block contains multiple hits. All URLs still pass the public URL policy.
        for match in re.finditer(r"(?m)^Title: ([^\r\n]*)\r?\nURL: (https?://\S+)", item["text"]):
            rows.append({"title": match[1], "url": match[2]})
    if not rows and result["content"]:
        raise WebResearchRefusal("provider_unavailable")
    return rows[:limit]


async def search(query: str, limit: int) -> list[dict[str, str]]:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "web_search_exa", "arguments": {"query": query, "numResults": limit}},
    }
    async with httpx.AsyncClient(timeout=9, trust_env=False, follow_redirects=False) as client:
        async with client.stream(
            "POST",
            ENDPOINT,
            json=payload,
            headers={"Accept": "application/json, text/event-stream", "Accept-Encoding": "identity"},
        ) as response:
            if response.status_code != 200:
                raise WebResearchRefusal("rate_limited" if response.status_code == 429 else "provider_unavailable")
            body = bytearray()
            async for chunk in response.aiter_raw():
                if len(body) + len(chunk) > MAX_BYTES:
                    raise WebResearchRefusal("provider_unavailable")
                body.extend(chunk)
    return parse_results(bytes(body), limit)
