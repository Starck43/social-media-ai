"""Inspect the literal outbound confirmation at the messenger HTTP boundary."""

import asyncio

import httpx
import pytest

from app.agent import runtime
from app.channels import listener, telegram
from app.channels.base import Inbound
from app.channels.max import MaxChannel
from app.channels.telegram import TelegramChannel

__source_only__ = True


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["telegram", "max"])
async def test_query_confirmation_is_plain_text_across_outgoing_parts(provider, monkeypatch):
    channel = (
        TelegramChannel(token="synthetic")
        if provider == "telegram"
        else MaxChannel(token="synthetic", api_base="https://max.invalid")
    )
    common = {"task_id": 7, "expected_version": 3, "step": "read_posts"}
    values = ["<b>literal</b> &amp; <i>terms</i>", "x < y & z > 0"]
    short = runtime._human_confirmation("work_task_update_queries", {**common, "queries": values})
    long = runtime._human_confirmation(
        "work_task_update_queries", {**common, "queries": values + [f"{i}: " + "q" * 175 for i in range(25)]}
    )
    replies = ["<b>обычный ответ</b>", "Проверьте.\n\n" + short, long]
    payloads = []

    async def poll():
        for i in range(len(replies)):
            yield Inbound(channel=provider, chat_id="7", user_id="9", text=str(i))
        raise asyncio.CancelledError

    async def reply(inbound):
        assert inbound.channel == provider and inbound.chat_id == "7"
        return replies[int(inbound.text)]

    async def config(platform):
        assert platform == "telegram"
        return {"api_base_url": "https://telegram.invalid"}

    async def post(self, url, *, json, **kwargs):
        payloads.append(json)
        if provider == "telegram":
            assert url.endswith("/sendMessage") and json["chat_id"] == "7"
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(payloads)}})
        assert url == "https://max.invalid/messages?chat_id=7"
        return httpx.Response(200, json={"message": {"body": {"mid": str(len(payloads))}}})

    monkeypatch.setattr(channel, "poll", poll)
    monkeypatch.setattr(runtime, "handle_inbound", reply)
    monkeypatch.setattr(telegram, "load_platform_config", config)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    await listener._consume_channel(channel)
    assert len(payloads) == 4
    field = "parse_mode" if provider == "telegram" else "format"
    assert payloads[0][field].lower() == "html" and payloads[0]["text"] == replies[0]
    assert all(field not in payload for payload in payloads[1:])
    assert payloads[1]["text"].startswith(replies[1])
    assert "".join(payload["text"] for payload in payloads[2:]) == long
