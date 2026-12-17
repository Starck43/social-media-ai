"""Opt-in Yandex Cloud WebSearch v2 transport. No redirects, retries or browser fallback."""

import base64
import json

import httpx
from lxml import etree
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from .contracts import WebResearchRefusal

ENDPOINT = "https://searchapi.api.cloud.yandex.net/v2/web/search"
MAX_RESPONSE = 2_000_000


class YandexSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="YANDEX_SEARCH_", env_file=".env", extra="ignore")

    enabled: bool = False
    tenant_id: int = Field(default=0, ge=0)
    daily_limit: int = Field(default=0, ge=0)
    folder_id: str = ""
    api_key: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)


def parse_results(body: bytes, limit: int) -> list[dict[str, str]]:
    xml = base64.b64decode(json.loads(body)["rawData"], validate=True)
    root = etree.fromstring(xml, parser=etree.XMLParser(no_network=True, resolve_entities=False, load_dtd=False))
    response = root.find("response")
    if root.tag != "yandexsearch" or response is None or root.getroottree().docinfo.doctype:
        raise WebResearchRefusal("provider_unavailable")
    error = response.find("error")
    if error is not None:
        if error.get("code") == "15":
            return []
        raise WebResearchRefusal("provider_unavailable")
    if response.find("results") is None:
        raise WebResearchRefusal("provider_unavailable")
    return [
        {
            "url": doc.findtext("url", "").strip(),
            "title": doc.xpath("string(title)")[:240],
            "snippet": doc.xpath("string(passages/passage)")[:400],
        }
        for doc in response.findall("results/grouping/group/doc")[:limit]
    ]


class YandexRunner:
    def __init__(self, settings: YandexSettings):
        self.settings = settings

    async def __call__(self, query: str, limit: int) -> list[dict[str, str]]:
        payload = {
            "query": {"searchType": "SEARCH_TYPE_RU", "queryText": query},
            "folderId": self.settings.folder_id.strip(),
            "groupSpec": {"groupMode": "GROUP_MODE_FLAT", "groupsOnPage": str(limit), "docsInGroup": "1"},
            "responseFormat": "FORMAT_XML",
        }
        headers = {
            "Authorization": "Api-Key " + self.settings.api_key.get_secret_value().strip(),
            "Accept-Encoding": "identity",
        }
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=8) as client:
            async with client.stream("POST", ENDPOINT, headers=headers, json=payload) as response:
                if response.status_code == 429:
                    raise WebResearchRefusal("rate_limited")
                if response.status_code != 200:
                    raise WebResearchRefusal("provider_unavailable")
                body = bytearray()
                async for chunk in response.aiter_raw():
                    if len(body) + len(chunk) > MAX_RESPONSE:
                        raise WebResearchRefusal("provider_unavailable")
                    body.extend(chunk)
        return parse_results(bytes(body), limit)
