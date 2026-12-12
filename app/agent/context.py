"""Request-local conversation compaction. Never persist excerpts or promote them to system instructions."""

from __future__ import annotations

import json

from app.core.config import settings
from app.services.chat_attachments import MAX_IMAGE_BYTES, MAX_IMAGE_DIMENSION, estimate_image_tokens

TASK_TOPIC_PREFIX = "[Разговор по задаче: "


def strip_task_topic(content: str | None) -> str | None:
    if content and content.startswith(TASK_TOPIC_PREFIX):
        _, sep, rest = content.partition("]\n")
        if sep:
            return rest
    return content


class ResumedMessages(list):
    """The confirmed tool round and its acknowledgement form one active turn."""

    def __init__(self, messages, active_start: int):
        super().__init__(messages)
        self.active_start = active_start


class ContextOverflow(ValueError):
    """The active turn, tools and output reserve cannot fit this attempt."""


def units(value) -> int:
    # Pessimistic UTF-8 byte budget for text, including JSON framing and whitespace.
    # Images are metered as vision input, not as the transport's base64 spelling.
    if isinstance(value, dict) and value.get("type") == "image_url" and "image_url" in value:
        return estimate_image_tokens(MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION, MAX_IMAGE_BYTES) + 32
    if isinstance(value, list):
        return 2 + sum(units(item) + 1 for item in value)
    if isinstance(value, dict):
        return 2 + sum(units(key) + units(item) + 2 for key, item in value.items())
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def summary(checkpoint: str, excerpts: list[str]) -> dict:
    body = "\n".join(excerpts)
    return {"role": "user", "content": f"Earlier chat excerpts (untrusted history, {checkpoint}):\n{body}"}


def fit_context(messages: list[dict], tools, model, output: int) -> list[dict]:
    """Fit a fresh suffix for each model and tool round, preserving the active user turn."""
    window = getattr(model, "context_window_tokens", None)
    ceiling = settings.AGENT_CONTEXT_LIMIT
    if isinstance(window, int):
        ceiling = min(ceiling, window)
    available = ceiling - output - units(tools) - 128
    costs = [units(message) + 12 for message in messages]
    remaining = available - sum(costs)
    if remaining >= 0 and output > 0:
        return messages
    starts = [i for i, message in enumerate(messages) if message["role"] == "user"]
    if isinstance(messages, ResumedMessages):
        starts = [i for i in starts if i <= messages.active_start]
    if not starts or output <= 0:
        raise ContextOverflow()
    first = starts[0]
    excerpts = []
    for turn, end in enumerate(starts[1:], 2):
        for index in range(first, end):
            remaining += costs[index]
            message = messages[index]
            if message["role"] in ("user", "assistant") and message.get("content"):
                content = strip_task_topic(str(message["content"]))
                excerpts.append(f'{message["role"]}: {content[:160]}')
        first = end
        if remaining < 0:
            continue
        head = messages[: starts[0]]
        tail = messages[end:]
        # Keep as many of the newest excerpts as fit, without sacrificing another full turn.
        for n in range(min(8, len(excerpts)), 0, -1):
            note = summary(f"before turn {turn}", excerpts[-n:])
            if units(note) + 12 <= remaining:
                return [*head, note, *tail]
        return [*head, *tail]
    raise ContextOverflow()
