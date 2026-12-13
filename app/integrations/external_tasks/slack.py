"""Resolve one selected Slack channel message via user OAuth, never an arbitrary URL or a thread."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .contract import ExternalTaskError, ProviderUnavailable, SourceAvailability
from .gateway import Gateway, Installation, read, require

_BASE = "https://slack.com/api/"
_ARCHIVE = re.compile(r"/archives/([CG][A-Z0-9]{2,30})/p([0-9]{10})([0-9]{6})/?")


@dataclass(frozen=True)
class MessageRef:
    connection_id: int
    team: str
    channel: str
    ts: str

    @property
    def key(self) -> str:
        return f"slack:{self.team}:{self.channel}:{self.ts}"


@dataclass(frozen=True)
class Message:
    ref: MessageRef
    permalink: str
    text: str = field(repr=False)  # render only, never persisted or fed to an agent


class SlackContext:
    def __init__(self, gateway: Gateway, installation: Installation):
        self.gateway = gateway
        self.installation = installation
        if (
            installation.provider != "slack"
            or not re.fullmatch(r"T[A-Z0-9]{2,30}", installation.namespace)
            or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}\.slack\.com", installation.hostname)
        ):
            raise ExternalTaskError("invalid_slack_installation")

    def parse(self, url: str) -> MessageRef:
        try:
            parts = urlsplit(url)
        except ValueError:
            raise ExternalTaskError("invalid_slack_link") from None
        match = _ARCHIVE.fullmatch(parts.path)
        if (
            not match
            or parts.scheme != "https"
            or parts.netloc != self.installation.hostname
            or parts.query
            or parts.fragment
            or any(c.isspace() for c in url)
        ):
            raise ExternalTaskError("invalid_slack_link")
        channel, seconds, micros = match.groups()
        return MessageRef(self.installation.connection_id, self.installation.namespace, channel, seconds + "." + micros)

    async def resolve(self, url: str) -> Message:
        ref = self.parse(url)
        i = self.installation
        denied = ProviderUnavailable(SourceAvailability.REAUTH_REQUIRED)
        grant = await require(self.gateway, i)
        if ref.channel not in grant.resources:
            raise denied
        # Public and private channel IDs can both begin with C. Classify from conversations.info.
        if not {"channels:read", "groups:read"}.intersection(grant.scopes):
            raise denied
        auth = await self._get("auth.test", {})
        if auth.get("team_id") != ref.team or auth.get("user_id") != i.subject or auth.get("bot_id"):
            raise denied
        info = await self._get("conversations.info", {"channel": ref.channel})
        channel = info.get("channel")
        if (
            not isinstance(channel, dict)
            or channel.get("id") != ref.channel
            or channel.get("is_member") is not True
            or channel.get("is_ext_shared") is not False
            or channel.get("is_im")
            or channel.get("is_mpim")
            or channel.get("is_pending_ext_shared")
            or type(channel.get("is_private")) is not bool
            or not (channel.get("is_channel") or channel.get("is_group"))
        ):
            raise denied
        kind = "groups" if channel["is_private"] else "channels"
        scopes = (kind + ":read", kind + ":history")
        data = await self._get(
            "conversations.history",
            {
                "channel": ref.channel,
                "oldest": ref.ts,
                "latest": ref.ts,
                "inclusive": "true",
                "limit": 1,
            },
            *scopes,
        )
        messages = data.get("messages")
        if (
            not isinstance(messages, list)
            or len(messages) != 1
            or ref.channel not in (await require(self.gateway, i, *scopes)).resources
        ):
            raise denied
        item = messages[0]
        if (
            not isinstance(item, dict)
            or item.get("type") != "message"
            or item.get("ts") != ref.ts
            or item.get("hidden")
            or item.get("subtype") in {"message_deleted", "tombstone", "message_changed"}
            or item.get("thread_ts", ref.ts) != ref.ts
        ):
            raise denied
        return Message(ref, url, str(item.get("text") or "")[:2000])

    async def _get(self, operation, params, *scopes):
        data = await read(self.gateway, self.installation, _BASE + operation, params, *scopes)
        if data.get("ok") is not True:
            if data.get("error") == "ratelimited":
                raise ExternalTaskError("provider_rate_limited")
            raise ProviderUnavailable(SourceAvailability.REAUTH_REQUIRED)
        return data
