"""Form adapter for the canonical task editor's social collection branch."""

import hashlib
import json
import re
from dataclasses import asdict
from datetime import time

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import get_current_user, has_permission
from app.integrations.catalog.task_capabilities import (
    TaskKind,
    dynamic_social_capabilities,
    selectable_social_capabilities,
)
from app.models import AgentScenario, Platform, Source
from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
from app.services.planner.canonical_tasks import task_service
from app.services.social.telegram_source_bindings import create_telegram_for_actor
from app.services.social.vk_access import parse_vk_selection
from app.services.social.vk_connections import VKConnectionDenied, connection_catalog
from app.services.task_execution_plans import execution_plan_service
from app.services.task_parameters import parse_collection_parameters, parse_step_parameters
from app.services.task_run_triggers import task_trigger_service
from app.services.task_source_eligibility import disk_choice_key, disk_choices
from app.tasks.cron import cron_to_human
from app.types import ActionType, SourceType
from app.web.task_service_inputs import CRM_ENTITY_CAPABILITY, correspondence_description, crm_choices

PLATFORMS = {"vk": "ВКонтакте", "telegram": "Telegram", "max": "MAX"}
PLATFORM_ORDER = ("vk", "telegram", "max")

VK_SOURCE_TYPES = (
    SourceType.USER,
    SourceType.GROUP,
    SourceType.PUBLIC,
    SourceType.PAGE,
    SourceType.EVENT,
)
TELEGRAM_SOURCE_TYPES = (
    SourceType.CHANNEL,
    SourceType.GROUP,
    SourceType.SUPERGROUP,
    SourceType.CHAT,
    SourceType.USER,
)
MAX_SOURCE_TYPES = (SourceType.CHANNEL, SourceType.CHAT)
PLATFORM_SOURCE_TYPES = {
    "vk": [{"value": st.db_value, "label": st.display_name} for st in VK_SOURCE_TYPES],
    "telegram": [{"value": st.db_value, "label": st.display_name} for st in TELEGRAM_SOURCE_TYPES],
    "max": [{"value": st.db_value, "label": st.display_name} for st in MAX_SOURCE_TYPES],
}
_VK_COMMUNITY_SOURCE_TYPES = frozenset({"group", "public", "page", "event"})


def _selected_platforms(form) -> list[str]:
    """Read selected social platforms from multi-select `platforms` or legacy single `platform`."""
    raw = form.getlist("platforms") if hasattr(form, "getlist") else form.get("platforms")
    if isinstance(raw, str):
        raw = [raw]
    if not raw:
        single = form.get("platform")
        raw = [single] if single else []
    selected: list[str] = []
    for item in raw:
        val = str(item or "").strip().lower()
        if val in PLATFORMS and val not in selected:
            selected.append(val)
    return sorted(selected, key=lambda key: PLATFORM_ORDER.index(key) if key in PLATFORM_ORDER else 99)


def _selected_source_types(form, platforms: str | list[str] | tuple[str, ...] | set[str]) -> list[str]:
    if isinstance(platforms, str):
        platform_list = [platforms] if platforms else []
    else:
        platform_list = [str(p or "").strip().lower() for p in platforms if p]
    allowed = {item["value"] for platform in platform_list for item in PLATFORM_SOURCE_TYPES.get(platform, ())}
    if "vk" in platform_list:
        allowed.add("search")  # Previously saved wizard drafts only.
    if not allowed:
        return []
    raw = form.getlist("source_types") if hasattr(form, "getlist") else form.get("source_types")
    if isinstance(raw, str):
        raw = [raw]
    if not raw:
        return []
    seen: list[str] = []
    for item in raw:
        val = str(item or "").strip().lower()
        if val in allowed and val not in seen:
            seen.append(val)
    return seen


def _derive_source_types(sources: list[dict]) -> list[str]:
    """Keep concrete binding metadata separate from the saved VK discovery scope."""
    derived: list[str] = []
    for source in sources:
        st = str(source.get("source_type") or "").strip().lower()
        if st and st != SourceType.SEARCH.db_value and st not in derived:
            derived.append(st)
    return derived


def _discovery_flags(selected_types: list[str]) -> tuple[bool, bool]:
    if not selected_types:
        return True, True
    people = "user" in selected_types
    communities = any(st in _VK_COMMUNITY_SOURCE_TYPES for st in selected_types)
    if not people and not communities:
        return True, True
    return people, communities


def discovery_kinds_from_source_types(selected_types: list[str]) -> list[str] | None:
    """Translate the wizard's source-type checkboxes into population search kinds.

    A task limited to «Группа»/«Публичная страница» must not get personal VK
    profiles in a phrase preview either. `None` keeps the editor's default (both
    kinds), which is what an empty or non-people/community selection means.
    """
    people, communities = _discovery_flags(selected_types)
    if people and communities:
        return None
    return [kind for kind, enabled in (("person", people), ("community", communities)) if enabled]


def _address_platform(raw, platforms):
    token = raw.casefold()
    if token.startswith(("@", "-100")) or re.match(r"^(?:https?://)?t\.me/", token):
        provider = "telegram"
    elif re.match(r"^(?:https?://)?(?:m\.)?vk\.com/|^(?:club|public|event|id)\d+$", token):
        provider = "vk"
    elif len(platforms) == 1:
        provider = platforms[0]
    else:
        raise ValueError("ambiguous_source_platform")
    if provider == "max" or provider not in platforms:
        raise ValueError("username_source_missing")
    return provider


def _normalize_username(raw: str) -> str:
    value = raw.strip().lstrip("@")
    for prefix in (
        "https://vk.com/",
        "http://vk.com/",
        "https://m.vk.com/",
        "http://m.vk.com/",
        "m.vk.com/",
        "vk.com/",
        "https://t.me/",
        "http://t.me/",
        "t.me/",
    ):
        if value.casefold().startswith(prefix):
            value = value[len(prefix) :]
            break
    value = value.split("?", 1)[0].split("#", 1)[0].strip("/")
    return value


def _infer_vk_source_type(external_id: str, selected_types: list[str]) -> SourceType:
    low = external_id.casefold()
    if re.fullmatch(r"club\d+", low):
        return SourceType.GROUP
    if re.fullmatch(r"public\d+", low):
        return SourceType.PUBLIC
    if re.fullmatch(r"event\d+", low):
        return SourceType.EVENT
    if re.fullmatch(r"id\d+", low):
        return SourceType.USER
    if "user" in selected_types:
        return SourceType.USER
    for val in selected_types:
        if val == SourceType.SEARCH.db_value:
            continue
        st = SourceType.get_by_value(val)
        if st is not None:
            return st
    return SourceType.USER


def _infer_telegram_source_type(external_id: str, selected_types: list[str]) -> SourceType:
    clean = external_id.strip()
    if clean.startswith("-100") and clean[4:].isdigit():
        return SourceType.CHANNEL
    if clean.startswith("-") and clean[1:].isdigit():
        return SourceType.GROUP
    if clean.isdigit():
        return SourceType.USER
    if "user" in selected_types and not any(t in selected_types for t in ("channel", "group")):
        return SourceType.USER
    if "group" in selected_types and "channel" not in selected_types:
        return SourceType.GROUP
    return SourceType.CHANNEL


async def _active_actor_telegram_grant(session, identity) -> dict | None:
    """Return metadata of the actor's active workspace Telegram grant (never selects secrets)."""
    from app.services.social.telegram_grant_access import owned_actor_connections, select_owned_connection

    tid, actor_id = identity[:2]
    return select_owned_connection(await owned_actor_connections(session, tid, actor_id), actor_id)


async def _reuse_named_source(session, row, actor_id, *, grant=None):
    """A released/quarantined or differently owned binding is not reactivatable."""
    if (
        row.lane_private
        or row.owner_task_id is not None
        or row.owner_card_id is not None
        or row.owner_user_id != actor_id
    ):
        raise ValueError("resource_unavailable")
    if grant is not None:
        params = row.params or {}
        if (
            params.get("mode", "auto") not in ("auto", "user")
            or params.get("token_owner", actor_id) != actor_id
            or params.get("telegram_authorization")
            != {"grant_id": grant["grant_id"], "authorization_revision": grant["authorization_revision"]}
        ):
            raise ValueError("resource_unavailable")
    if not row.is_active:
        if not _allowed("source", ActionType.UPDATE):
            raise ValueError("resource_unavailable")
        row.is_active = True
        await session.flush()
    return row.id


def _allowed(resource, action):
    return has_permission(get_current_user(), resource, action)


async def _sources(session, identity, ids=None):
    from app.services.task_source_eligibility import social_sources

    return await social_sources(session, identity, ids)


async def editor_options():
    empty = {
        "platforms": {},
        "source_types": PLATFORM_SOURCE_TYPES,
        "sources": [],
        "scenarios": [],
        "scenario_descriptions": {},
        "scenario_task_types": {},
        "scenario_defaults": {},
        "crm_connections": [],
        "has_crm_connection": False,
        "work_inventory": [],
        "can_create_scenario": False,
    }
    if not all(_allowed("plannertask", action) for action in (ActionType.VIEW, ActionType.UPDATE)):
        return empty
    if not _allowed("source", ActionType.VIEW):
        return empty
    async with async_session_maker() as session:
        try:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
        except PermissionError:
            return empty
        sources = await _sources(session, identity)
        from app.integrations.google_drive.connection import google_drive_configured
        from app.services.connections.visibility import provider_allowed

        folders, folders_limited = await disk_choices(session, identity)
        drive_visible = google_drive_configured() and await provider_allowed(session, identity[1], "google_drive")
        scenarios = []
        scenario_descriptions: dict[str, str] = {}
        scenario_task_types: dict[str, str] = {}
        crm_entity_kinds = {}
        scenario_defaults: dict[str, dict[str, bool]] = {}
        can_analyze = _allowed("source", ActionType.ANALYZE) and _allowed("agentscenario", ActionType.VIEW)
        if can_analyze:
            rows = list(
                await session.execute(
                    select(
                        AgentScenario.id,
                        AgentScenario.name,
                        AgentScenario.description,
                        AgentScenario.task_type,
                        AgentScenario.content_types,
                        AgentScenario.scope,
                    )
                    .where(AgentScenario.tenant_id == identity[0], AgentScenario.is_active.is_(True))
                    .order_by(AgentScenario.name, AgentScenario.id)
                )
            )
            scenarios = [(row.id, row.name) for row in rows]
            scenario_descriptions = {str(row.id): (row.description or "").strip() for row in rows}
            scenario_task_types = {str(row.id): (getattr(row, "task_type", None) or "social") for row in rows}
            scenario_defaults = {str(row.id): _scenario_collection_defaults(row.content_types) for row in rows}
            for row in rows:
                if scenario_task_types[str(row.id)] == "crm" and isinstance(row.scope, dict):
                    crm = row.scope.get("crm")
                    kind = crm.get("entity_kind") if isinstance(crm, dict) else None
                    if isinstance(kind, str) and kind in CRM_ENTITY_CAPABILITY:
                        crm_entity_kinds[str(row.id)] = kind
    from app.services.task_source_eligibility import search_choice
    from app.services.work_sources.inventory import inventory_work_and_calendar_providers

    async with async_session_maker() as inv_session:
        public_search = await search_choice(inv_session, identity)
        work_inventory = [
            entry.to_dict()
            for entry in await inventory_work_and_calendar_providers(
                inv_session,
                tenant_id=identity[0],
                actor_id=identity[1],
                include_external_connections=_allowed("source", ActionType.VIEW),
            )
        ]

    connections = await connection_options()
    return {
        "platforms": PLATFORMS,
        "source_types": PLATFORM_SOURCE_TYPES,
        "connections": connections,
        "drive_visible": drive_visible,
        "disk_folders": folders,
        "disk_limited": folders_limited,
        **await crm_choices(),
        "crm_entity_kinds": crm_entity_kinds,
        "work_inventory": work_inventory,
        "sources": sources,
        "scenarios": scenarios,
        "scenario_descriptions": scenario_descriptions,
        "scenario_task_types": scenario_task_types,
        "public_search": public_search,
        "scenario_defaults": scenario_defaults,
        "can_create_scenario": can_analyze and _allowed("agentscenario", ActionType.CREATE),
        "can_digest": _allowed("digestrun", ActionType.CREATE),
        "contact_adoption_workspace": (
            identity[0]
            if getattr(settings, "CONTACT_PROFILE_SHARING_ENABLED", False)
            and all(
                _allowed(resource, action)
                for resource, action in (
                    ("contact", ActionType.VIEW),
                    ("contact", ActionType.UPDATE),
                    ("unifiedmessage", ActionType.VIEW),
                )
            )
            else None
        ),
    }


async def connection_options():
    from app.integrations.catalog import PROVIDERS
    from app.integrations.catalog.crm_gate import CRM_PROVIDERS
    from app.models import WorkspaceConnection
    from app.services.connections.visibility import connection_visible_clause, hidden_providers

    can_read_messages = _allowed("unifiedmessage", ActionType.VIEW)
    can_select_profile = can_read_messages and getattr(settings, "CONTACT_PROFILE_SHARING_ENABLED", False)

    def direct_mail_history(row):
        from app.services.communications.history_intake import HistoryUnavailable, history_binding

        try:
            binding = history_binding(row)
        except HistoryUnavailable:
            return False
        return bool(row.state == "verified" and binding and binding.chat_id is None and binding.folders)

    async with async_session_maker() as session:
        identity = await task_service.action_actor(session, ActionType.VIEW)
        rows = await session.scalars(
            select(WorkspaceConnection).where(
                WorkspaceConnection.tenant_id == identity[0],
                WorkspaceConnection.owner_user_id == identity[1],
                connection_visible_clause(await hidden_providers(session, identity[1])),
                WorkspaceConnection.is_active.is_(True),
            )
        )
        return [
            {
                "id": row.id,
                "provider_id": row.provider_id,
                "platform": PROVIDERS[row.provider_id].platform,
                "label": row.label or PROVIDERS[row.provider_id].label,
                "account_key": row.account_key,
                "ready": row.state == "verified",
                "is_crm": row.provider_id in CRM_PROVIDERS,
                "is_correspondence": bool(scope),
                "correspondence_scope": scope,
                **({"contact_adoption_source": True} if can_select_profile and direct_mail_history(row) else {}),
            }
            for row in rows
            if row.provider_id in PROVIDERS
            for scope in [correspondence_description(row) if can_read_messages else None]
        ]


async def create_editor_scenario(form):
    from app.services.ai.scenario import scenario_service

    if not _allowed("source", ActionType.ANALYZE) or not all(
        _allowed("agentscenario", action) for action in (ActionType.VIEW, ActionType.CREATE)
    ):
        raise PermissionError("scenario_create_denied")
    name = form.get("scenario_name", "").strip()
    prompt = form.get("scenario_prompt", "").strip()
    if not 0 < len(name) <= 120 or not 0 < len(prompt) <= 20000:
        raise ValueError("invalid_scenario")
    async with async_session_maker() as session:
        tenant_id, _, _ = await task_service.action_actor(session, ActionType.UPDATE)
    return await scenario_service.create_scenario(
        tenant_id=tenant_id, name=name, base_prompt=prompt, content_types=["posts"]
    )


def _phrases(text, match, *, split_commas: bool = False):
    parts = re.split(r"[,\n]", text) if split_commas else text.splitlines()
    phrases = [part.strip() for part in parts if part.strip()]
    if len(phrases) > 50 or any(len(query) > 200 for query in phrases) or match not in {"all", "any"}:
        raise ValueError("invalid_queries")
    return phrases


DEFAULT_DISCOVERY_KINDS = ("person", "community")


def _normalize_discovery_kinds(kinds) -> list[str]:
    from app.services.collection.population import PopulationError

    if kinds is None:
        return list(DEFAULT_DISCOVERY_KINDS)
    requested: set[str] = set()
    for kind in kinds:
        value = str(kind or "").strip().lower()
        if value not in DEFAULT_DISCOVERY_KINDS:
            raise PopulationError("population_search_unsupported", hint="Доступен поиск только по людям и сообществам.")
        requested.add(value)
    if not requested:
        raise PopulationError(
            "population_search_unsupported", hint="Выберите хотя бы один тип поиска: люди или сообщества."
        )
    return [kind for kind in DEFAULT_DISCOVERY_KINDS if kind in requested]


def _scenario_collection_defaults(content_types) -> dict[str, bool]:
    """Derive collection flags (comments, likes, reposts) from a scenario's content_types."""
    lowered = {str(value).strip().lower() for value in (content_types or ()) if str(value).strip()}
    return {
        "comments": "comments" in lowered,
        "likes": "reactions" in lowered,
        "reposts": "reactions" in lowered,
    }


def _form_values_list(form, key: str) -> list[str]:
    if hasattr(form, "getlist"):
        return [str(v).strip().lower() for v in form.getlist(key) if str(v).strip()]
    raw = form.get(key)
    if isinstance(raw, (list, tuple)):
        return [str(v).strip().lower() for v in raw if str(v).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip().lower()]
    return []


def _selected_collection_details(
    form, *, scenario_defaults: dict[str, bool] | None = None
) -> tuple[list[str], list[str]]:
    """Resolve collection content_types and engagement_types from form overrides or scenario defaults."""
    has_explicit = (
        form.get("collection_details_present") == "1"
        or "collection_content_types" in form
        or "collection_engagement_types" in form
    )
    if has_explicit:
        ct_values = set(_form_values_list(form, "collection_content_types"))
        et_values = set(_form_values_list(form, "collection_engagement_types"))
        content_types = ["posts", *(["comments"] if "comments" in ct_values else [])]
        engagement_types = [item for item in ("likes", "reposts") if item in et_values]
        return content_types, engagement_types
    if scenario_defaults:
        content_types = ["posts", *(["comments"] if scenario_defaults.get("comments") else [])]
        engagement_types = [item for item in ("likes", "reposts") if scenario_defaults.get(item)]
        return content_types, engagement_types
    return ["posts"], []


async def _scenario_defaults_for_id(session, tenant_id: int, scenario_id: str) -> dict[str, bool] | None:
    if not scenario_id or not scenario_id.isdigit() or not callable(getattr(session, "scalar", None)):
        return None
    content_types = await session.scalar(
        select(AgentScenario.content_types).where(
            AgentScenario.tenant_id == tenant_id,
            AgentScenario.id == int(scenario_id),
        )
    )
    if content_types is None:
        return None
    return _scenario_collection_defaults(content_types)


def _collection(
    queries,
    match,
    *,
    discover=False,
    inferred=False,
    city=None,
    people=True,
    communities=True,
    content_types=None,
    engagement_types=None,
):
    raw: dict = {"queries": queries, "queries_match": match}
    if content_types is not None:
        normalized_ct = [str(item).strip().lower() for item in content_types if str(item).strip()]
        invalid_ct = set(normalized_ct) - {"posts", "comments"}
        if invalid_ct:
            raise ValueError("invalid_collection_content_types")
        raw["content_types"] = ["posts", *(["comments"] if "comments" in normalized_ct else [])]
    if engagement_types is not None:
        normalized_et = [str(item).strip().lower() for item in engagement_types if str(item).strip()]
        invalid_et = set(normalized_et) - {"likes", "reposts"}
        if invalid_et:
            raise ValueError("invalid_collection_engagement_types")
        raw["engagement_types"] = [item for item in ("likes", "reposts") if item in normalized_et]
    if discover and queries:
        raw["discovery"] = {
            **({} if inferred else {"queries": queries, "queries_match": match}),
            "people": bool(people),
            "communities": bool(communities),
        }
        raw["candidates"] = {"confirm": "auto"}
        if city:
            raw["discovery"]["city"] = city
    return parse_collection_parameters(raw)


async def _editor_city(identity, pin, name, selected, *, popular=False):
    from app.services.collection.population import PopulationError, choose_city, city_choices, population_client
    from app.services.social.vk_access import VKSelection
    from app.services.social.vk_connections import check_canonical_read_access
    from app.services.social.vk_task_access import vk_task_access_scope

    if not name and not popular:
        if selected:
            raise ValueError("population_city_invalid")
        return [], None
    if len(name) > 120:
        raise ValueError("population_city_invalid")
    # City lookup is a directory read. Prefer service access (database.getCities
    # rejects personal tokens with VK error 1051).
    api = VKSelection("api")
    authority = {"tenant_id": identity[0], "actor_id": identity[1]}
    decision = await check_canonical_read_access(api, **authority, required_methods=frozenset({"database.getCities"}))
    active_pin = api if decision.allowed else pin
    if active_pin is None:
        raise PopulationError(
            "population_auth_required",
            hint="Для поиска города через VK API настройте сервисный ключ VK_SERVICE_KEY или подключите VK.",
        )
    with vk_task_access_scope(active_pin, **authority, canonical_read=True):
        choices = await city_choices(await population_client("vk"), name, owner_user_id=identity[1])
    return choices, choose_city(choices, int(selected) if selected else None)


async def editor_vk_cities(query: str, city_id: int | None = None) -> dict:
    """Resolve matching VK cities and city_id via database.getCities without requiring phrases."""
    from app.services.collection.population import PopulationError

    if not _allowed("source", ActionType.VIEW):
        raise PermissionError("source_view_required")
    clean = (query or "").strip()
    if len(clean) == 1 or (not clean and city_id):
        return {"cities": [], "city_id": None, "city_ambiguous": False}
    async with async_session_maker() as session:
        identity = await task_service.action_actor(session, ActionType.UPDATE)
    pin = None
    try:
        catalog = await connection_catalog(tenant_id=identity[0], actor_id=identity[1], canonical_read=True)
    except VKConnectionDenied:
        catalog = {}
    candidates = [row for row in catalog.get("connections", []) if row["state"] in ("connected", "renewal_unverified")]
    candidates.sort(key=lambda row: row["mode"] != "api")
    if candidates:
        pin = parse_vk_selection(candidates[0]["selection"])
    if pin is None:
        raise PopulationError(
            "population_auth_required",
            hint="Для поиска города подключите VK или задайте сервисный ключ VK_SERVICE_KEY.",
        )
    choices, selected = await _editor_city(identity, pin, clean, city_id, popular=not clean)
    return {
        "cities": choices,
        "city_id": selected,
        "city_ambiguous": bool(choices and not selected),
    }


async def _resolve_social_source_or_deny(session, identity, source_id: int, *, platform: str = "vk") -> dict:
    """Resolve one social source owned/accessible by the actor, or fail closed on foreign sources."""
    from app.services.collection.population import PopulationError

    label = "Telegram" if platform == "telegram" else "ВКонтакте"
    sources = await _sources(session, identity, [source_id])
    if not sources:
        if await session.scalar(select(Source.id).where(Source.id == source_id)) is not None:
            raise PermissionError("source_view_required")
        raise PopulationError("resource_unavailable", hint=f"Источник недоступен. Проверьте подключение {label}.")
    if sources[0]["platform"] != platform:
        raise PopulationError("resource_unavailable", hint=f"Источник недоступен. Проверьте подключение {label}.")
    return sources[0]


async def _resolve_vk_source_or_deny(session, identity, source_id: int) -> dict:
    return await _resolve_social_source_or_deny(session, identity, source_id, platform="vk")


async def sandbox_sources(source_id: int | None = None, *, platform: str = "vk") -> list[dict]:
    """List actor-accessible sources for the discovery sandbox, fencing foreign source_id."""
    target_platform = "telegram" if str(platform or "").strip().lower() == "telegram" else "vk"
    if not _allowed("source", ActionType.VIEW):
        raise PermissionError("source_view_required")
    async with async_session_maker() as session:
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        sources = [row for row in await _sources(session, identity) if row["platform"] == target_platform]
        if source_id is not None and not any(row["id"] == source_id for row in sources):
            await _resolve_social_source_or_deny(session, identity, source_id, platform=target_platform)
    return sources


async def sandbox_vk_sources(source_id: int | None = None) -> list[dict]:
    return await sandbox_sources(source_id=source_id, platform="vk")


async def editor_discovery(
    source_id,
    text,
    match,
    city,
    city_id,
    *,
    kinds: list[str] | None = None,
    limit: int = 10,
    split_commas: bool = True,
    platform: str = "vk",
):
    from app.services.collection.population import MAX_SEARCH_PAGE, PopulationError, preview_population
    from app.services.social.vk_task_access import vk_task_access_scope

    if not _allowed("source", ActionType.VIEW):
        raise PermissionError("source_view_required")
    target_platform = "telegram" if str(platform or "").strip().lower() == "telegram" else "vk"
    selected_kinds = _normalize_discovery_kinds(kinds)
    bounded_limit = max(1, min(int(limit), MAX_SEARCH_PAGE))
    phrases = _phrases(text, match, split_commas=split_commas)
    if not phrases:
        raise ValueError("discovery_needs_phrases")
    async with async_session_maker() as session:
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        source = (
            await _resolve_social_source_or_deny(session, identity, source_id, platform=target_platform)
            if source_id
            else None
        )

    if target_platform == "telegram":
        from app.services.social.telegram_runtime import telegram_connection_catalog

        tg_catalog = await telegram_connection_catalog(tenant_id=identity[0], actor_id=identity[1])
        from app.services.social.telegram_grant_access import select_owned_connection

        selected = select_owned_connection(
            tg_catalog["connections"], identity[1], grant_id=source["pin"]["grant_id"] if source else None
        )
        if not selected or (source and selected["authorization_revision"] != source["pin"]["authorization_revision"]):
            raise PopulationError(
                "population_auth_required",
                hint=(
                    "Для поиска каналов, групп и людей в Telegram подключите "
                    "Telegram-аккаунт в настройках пространства."
                ),
            )
        result = await preview_population(
            tenant_id=identity[0],
            platform_key="telegram",
            grant_id=selected["grant_id"],
            authorization_revision=selected["authorization_revision"],
            queries=phrases,
            kinds=selected_kinds,
            city_name=city or None,
            limit=bounded_limit,
            owner_user_id=identity[1],
            queries_match=match,
        )
        return {**result, "cities": [], "city_id": None, "city_ambiguous": False}

    if source is not None:
        pin = parse_vk_selection(source["pin"]["selection"])
    else:
        catalog = await connection_catalog(tenant_id=identity[0], actor_id=identity[1], canonical_read=True)
        candidates = [
            row for row in catalog.get("connections", []) if row["state"] in ("connected", "renewal_unverified")
        ]
        candidates.sort(key=lambda row: row["mode"] != "user")
        if not candidates:
            raise PopulationError(
                "population_auth_required", hint="Для поиска людей и сообществ подключите личный аккаунт VK."
            )
        pin = parse_vk_selection(candidates[0]["selection"])
    choices, selected = await _editor_city(identity, pin, city, city_id)
    result = {"entities": [], "limited": False}
    if not choices or selected:
        if pin.mode != "user":
            raise PopulationError(
                "population_auth_required", hint="Для поиска людей и сообществ подключите личный аккаунт VK."
            )
        with vk_task_access_scope(pin, tenant_id=identity[0], actor_id=identity[1], canonical_read=True):
            result = await preview_population(
                tenant_id=identity[0],
                platform_key="vk",
                queries=phrases,
                kinds=selected_kinds,
                city_id=selected,
                limit=bounded_limit,
                owner_user_id=identity[1],
                queries_match=match,
            )
    return {**result, "cities": choices, "city_id": selected, "city_ambiguous": bool(choices and not selected)}


async def social_plan(session, identity, form, *, task_id=None):
    platforms = _selected_platforms(form)
    ids = [int(value) for value in form.getlist("source_ids")]
    usernames = form.get("usernames", "").replace(",", " ").split()
    if usernames:
        from app.models import Tenant
        from app.services.tenancy.limits import check_source_limit

        async def check_quota():
            tenant = await session.get(Tenant, identity[0])
            if not tenant or await check_source_limit(tenant, session=session):
                raise ValueError("source_limit")

        available = await _sources(session, identity)
        matched = []
        vk_platform = None
        tg_platform = None
        tg_grant = None
        for username in usernames:
            raw_token = username.strip()
            name = _normalize_username(raw_token)
            if not name:
                raise ValueError("username_source_missing")
            provider = _address_platform(raw_token, platforms)
            pattern = r"(?:-100[0-9]+|[a-z][a-z0-9_]{0,31})" if provider == "telegram" else r"[a-z0-9_][a-z0-9_.-]*"
            if raw_token.startswith("@@") or not re.fullmatch(pattern, name, re.ASCII | re.I):
                raise ValueError("username_source_missing")
            source = next(
                (
                    source
                    for source in available
                    if source["platform"] == provider and str(source["external_id"]).casefold() == name.casefold()
                ),
                None,
            )
            if source is not None:
                matched.append(source["id"])
                continue
            if provider == "telegram" and _allowed("source", ActionType.CREATE):
                if tg_grant is None:
                    tg_grant = await _active_actor_telegram_grant(session, identity)
                    if tg_grant is None:
                        raise ValueError("telegram_grant_required")
                if tg_platform is None:
                    tg_platform_type = dynamic_social_capabilities()["telegram"][1].platform_type
                    tg_platform = await session.scalar(
                        select(Platform)
                        .where(Platform.platform_type == tg_platform_type, Platform.is_active.is_(True))
                        .order_by(Platform.id)
                        .limit(1)
                    )
                    if tg_platform is None:
                        raise ValueError("resource_unavailable")
                existing_row = await session.scalar(
                    select(Source)
                    .where(
                        Source.tenant_id == identity[0],
                        Source.platform_id == tg_platform.id,
                        Source.external_id == name,
                    )
                    .with_for_update()
                )
                if existing_row is not None:
                    matched.append(await _reuse_named_source(session, existing_row, identity[1], grant=tg_grant))
                else:
                    await check_quota()
                    created_source = await create_telegram_for_actor(
                        session=session,
                        platform_id=tg_platform.id,
                        tenant_id=identity[0],
                        actor_id=identity[1],
                        source_type=_infer_telegram_source_type(name, []),
                        external_id=name,
                        name=f"@{name}" if not name.lstrip("-").isdigit() else name,
                        grant=tg_grant,
                    )
                    matched.append(created_source.id)
            elif provider == "vk" and _allowed("source", ActionType.CREATE):
                if vk_platform is None:
                    catalog = await connection_catalog(tenant_id=identity[0], actor_id=identity[1], canonical_read=True)
                    if not any(
                        row["state"] in ("connected", "renewal_unverified") for row in catalog.get("connections", [])
                    ):
                        raise ValueError("resource_unavailable")
                    platform_type = dynamic_social_capabilities()["vk"][1].platform_type
                    vk_platform = await session.scalar(
                        select(Platform)
                        .where(Platform.platform_type == platform_type, Platform.is_active.is_(True))
                        .order_by(Platform.id)
                        .limit(1)
                    )
                    if vk_platform is None:
                        raise ValueError("resource_unavailable")
                existing_row = await session.scalar(
                    select(Source)
                    .where(
                        Source.tenant_id == identity[0],
                        Source.platform_id == vk_platform.id,
                        Source.external_id == name,
                    )
                    .with_for_update()
                )
                if existing_row is not None:
                    matched.append(await _reuse_named_source(session, existing_row, identity[1]))
                else:
                    await check_quota()
                    created_source = await Source.objects.create(
                        platform_id=vk_platform.id,
                        tenant_id=identity[0],
                        source_type=_infer_vk_source_type(name, []),
                        external_id=name,
                        name=name,
                        params={"mode": "auto"},
                        owner_user_id=identity[1],
                        is_active=True,
                        session=session,
                    )
                    await session.flush()
                    matched.append(created_source.id)
            else:
                raise ValueError("username_source_missing")
        ids = sorted(set(ids + matched))
    if len(ids) > 100 or len(ids) != len(set(ids)) or not platforms:
        raise ValueError("select_resource")
    sources = await _sources(session, identity, ids) if ids else []
    if {s["id"] for s in sources} != set(ids) or any(
        s["platform"] not in platforms or s["query_anchor"] for s in sources
    ):
        raise ValueError("resource_unavailable")
    search_platforms = [key for key in platforms if not any(s["platform"] == key for s in sources)]
    match = form.get("queries_match", "any")
    queries = _phrases(form.get("queries", ""), match)
    if "max" in search_platforms:
        raise ValueError("max_sources_unavailable")
    if search_platforms and not queries:
        raise ValueError("discovery_needs_phrases")
    for provider in search_platforms:
        sources.append(await _search_resource(session, identity, task_id, provider))
    if len(sources) > 100:
        raise ValueError("select_resource")
    city = None
    if "vk" in search_platforms and (form.get("city", "").strip() or form.get("city_id")):
        from app.services.collection.population import PopulationError

        name = form.get("city", "").strip()
        vk_source = next((source for source in sources if source["platform"] == "vk"), None)
        vk_pin = parse_vk_selection(vk_source["pin"]["selection"]) if vk_source else None
        try:
            _, selected = await _editor_city(identity, vk_pin, name, form.get("city_id"))
        except PopulationError as exc:
            raise ValueError(exc.code) from exc
        if not selected:
            raise ValueError("population_city_ambiguous")
        city = {"name": name, "id": selected}
    scenario_id = str(form.get("scenario_id", "") or "").strip()
    scenario_defaults = await _scenario_defaults_for_id(session, identity[0], scenario_id)
    content_types, engagement_types = _selected_collection_details(form, scenario_defaults=scenario_defaults)
    if "vk" not in platforms:
        engagement_types = []
        if "telegram" not in platforms:
            content_types = ["posts"]
    parameters = {
        "collection": _collection(
            queries,
            match,
            discover=bool(search_platforms),
            city=city,
            inferred=True,
            content_types=content_types,
            engagement_types=engagement_types,
        )
    }
    parameters["search_platforms"] = search_platforms
    window = (form.get("window_type") or "").strip()
    if window == "since":
        start_date = (form.get("start_date") or "").strip()
        if not start_date:
            raise ValueError("invalid_read_window")
        parameters["window"] = {"type": "since", "start": start_date}
    elif window == "fixed":
        parameters["window"] = {
            "type": "fixed",
            "start": (form.get("start_date") or "").strip() or None,
            "end": (form.get("end_date") or "").strip() or None,
        }
    elif window == "rolling":
        parameters["window"] = {"type": "rolling", "days": int(form.get("rolling_days", ""))}
    elif window:
        raise ValueError("invalid_read_window")
    bindings = [
        {
            "name": f"source_{source['id']}",
            "resource_id": source["id"],
            "capability": source["capability"],
            "credential_pin": source["pin"],
        }
        for source in sorted(sources, key=lambda item: item["id"])
    ]
    steps = [
        {
            "name": "collect",
            "operation": "social.collect",
            "bindings": [binding["name"] for binding in bindings],
            "parameters": parameters,
        }
    ]
    scenario_id = str(form.get("scenario_id", "") or "").strip()
    if scenario_id:
        steps.append(
            {
                "name": "analyze",
                "operation": "social.analyze",
                "inputs": {"posts": ["collect"]},
                "scenario_id": int(scenario_id),
            }
        )
    trigger = editor_trigger(form)
    return {
        "bindings": bindings,
        "steps": steps,
        "trigger": trigger,
        "pay_with_own_account": bool(scenario_id),
    }, sources


async def web_plan(session, identity, form):
    """Bind public discovery explicitly; old test revisions never opt into live search."""
    mode = str(form.get("web_mode", "query"))
    if mode not in {"query", "urls", "both", "global", "global_and_urls", "exa", "exa_and_urls"}:
        raise ValueError("invalid_step_parameters")
    explicit_urls = mode in {"urls", "both", "global_and_urls", "exa_and_urls"}
    scenario_id = str(form.get("web_scenario_id", "") or "").strip()
    if scenario_id:
        if not scenario_id.isdigit() or int(scenario_id) <= 0:
            raise ValueError("invalid_scenario")
        scenario = await session.scalar(
            select(AgentScenario).where(
                AgentScenario.id == int(scenario_id),
                AgentScenario.tenant_id == identity[0],
                AgentScenario.is_active.is_(True),
            )
        )
        if scenario is None or scenario.task_type not in {"documents", "general"}:
            raise ValueError("invalid_scenario")
    elif mode in {"query", "both"}:
        raise ValueError("invalid_scenario")
    steps = []
    if mode != "urls":
        parameters = {
            "query": str(form.get("web_query", "") or ""),
            "max_results": int(form.get("web_max_results", "3")),
            "fetch_top_n": int(form.get("web_fetch_top_n", "2")),
        }
        if mode in {"global", "global_and_urls", "exa", "exa_and_urls"}:
            parameters["source"] = "exa" if mode.startswith("exa") else "global_web"
        parse_step_parameters("web.search", parameters)
        steps.append({"name": "search", "operation": "web.search", "parameters": parameters})
    fetch_parameters = {
        "urls": (
            [line.strip() for line in str(form.get("web_urls", "") or "").splitlines() if line.strip()]
            if explicit_urls
            else []
        ),
        "max_bytes": int(form.get("web_max_bytes", "512000")),
        "timeout_seconds": float(form.get("web_timeout_seconds", "10")),
        "save_evidence": form.get("web_save_evidence") == "yes",
        "data_boundary": str(form.get("web_data_boundary", "cloud")),
        "fetch_mode": "http_plain",
    }
    if explicit_urls and not fetch_parameters["urls"]:
        raise ValueError("invalid_step_parameters")
    parse_step_parameters("web.fetch", fetch_parameters)
    fetch = {"name": "fetch", "operation": "web.fetch", "parameters": fetch_parameters}
    if mode != "urls":
        fetch["inputs"] = {"pages": ["search"]}
    steps.append(fetch)
    from app.services.ai.param_registry import ALL_PAYLOAD_PARAMS

    targets = {
        key: [line.strip() for line in str(form.get(f"web_target_{key}", "") or "").splitlines() if line.strip()]
        for key in sorted(ALL_PAYLOAD_PARAMS)
        if form.get(f"web_target_{key}")
    }
    analysis = {"targets": targets, "result_hint": str(form.get("web_result_hint", "") or "") or None}
    if not scenario_id:
        analysis["method"] = "brief_v1"
    parse_step_parameters("web.analyze", analysis)
    steps.append(
        {
            "name": "analyze",
            "operation": "web.analyze",
            "inputs": {"pages": ["fetch"]},
            **({"scenario_id": int(scenario_id)} if scenario_id else {}),
            "parameters": analysis,
        }
    )
    plan = {"steps": steps, "trigger": editor_trigger(form), "pay_with_own_account": True}
    parse_execution_plan(json.dumps(plan))
    return plan, []


def editor_kind(form, *, default: TaskKind) -> TaskKind:
    """Only omitted legacy values have a default. Never reinterpret an explicit other kind."""
    values = form.getlist("task_type") if hasattr(form, "getlist") else []
    if len(values) > 1:
        raise ValueError("invalid_task_kind")
    if form.get("task_type") in ("erp", "onec"):
        raise ValueError("erp_unavailable")
    return TaskKind(form.get("task_type", default))


async def _selected_disks(session, identity, keys, *, partial=False):
    if isinstance(keys, str):
        keys = [keys]
    if not keys or len(keys) > 8 or len(set(keys)) != len(keys) or not _allowed("source", ActionType.VIEW):
        return []
    folders, _ = await disk_choices(session, identity)
    available = {f["disk_key"]: f for f in folders}
    return (
        [available[key] for key in keys if key in available] if partial or all(key in available for key in keys) else []
    )


def _disk_plan(bindings, limit, trigger):
    names = ["folder" if i == 0 else f"folder_{i+1}" for i in range(len(bindings))]
    return {
        "version": 1,
        "trigger": trigger,
        "bindings": [{"name": name, **binding} for name, binding in zip(names, bindings, strict=True)],
        "steps": [
            {
                "name": "list_files",
                "operation": "disk.list_folder",
                "bindings": names,
                "parameters": {"max_items": limit},
            }
        ],
    }


async def editor_plan(session, identity, form, *, task_id=None, browser_session=None, creating=False):
    kind = editor_kind(form, default=TaskKind.SOCIAL)
    if kind in (TaskKind.DOCUMENTS, TaskKind.CRM):
        crm = kind == TaskKind.CRM
        keys = form.getlist("disk_key") if hasattr(form, "getlist") else form.get("disk_key")
        if crm:
            plan, labels = await crm_plan(session, identity, form)
            if form.get("crm_deal_files") != "yes":
                if keys:
                    raise ExecutionPlanError("invalid_step_parameters")
                return plan, labels
            params = plan["steps"][0]["parameters"]
            if params["entity_kind"] != "deal" or params["destination"] != "preview" or not params["dry_run"]:
                raise ExecutionPlanError("invalid_step_parameters")
        folders = await _selected_disks(session, identity, keys)
        if not folders or (crm and any(f["provider"] == "google_drive" for f in folders)):
            raise ValueError("disk_folder_required")
        if task_id is not None:
            from app.web.task_folder_picker import require_confirmed

            await require_confirmed(session, identity, task_id, folders, form, browser_session, creating=creating)
        raw = str(form.get("disk_limit", "100"))
        if not re.fullmatch(r"[0-9]{1,4}", raw) or not 1 <= int(raw) <= 1000:
            raise ValueError("invalid_disk_limit")
        disks = _disk_plan([f["binding"] for f in folders], int(raw), editor_trigger(form))
        names = [{"name": f["disk_name"]} for f in folders]
        if not crm:
            return disks, names
        # The two independent read ports never pass folder contents to the CRM.
        disks["steps"][0]["on_failure"] = "continue_partial"
        plan["steps"].extend(disks["steps"])
        plan["bindings"].extend(disks["bindings"])
        return plan, labels + names
    if kind == TaskKind.WEB:
        return await web_plan(session, identity, form)
    if kind == TaskKind.MAIL:
        return await mail_plan(session, identity, form)
    if kind == TaskKind.WORK:
        return await work_plan(session, identity, form)
    if kind == TaskKind.SOCIAL:
        return await social_plan(session, identity, form, task_id=task_id)
    raise ValueError("invalid_task_kind")


def _serializer():
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt="task-editor-plan-v1")


def _claims(identity, task, raw):
    return [*identity[:2], task.id, task.version, hashlib.sha256(raw.encode()).hexdigest()]


async def prepare_plan(
    session, task, form, *, confirmation=None, direct_publish=False, browser_session=None, creating=False
):
    identity = await task_service.action_actor(session, ActionType.UPDATE)
    current = None if creating else await execution_plan_service._revision(session, task)
    if current is not None:
        from app.core.pii import decrypt_pii

        stored_plan = json.loads(decrypt_pii(current.definition_encrypted))["plan"]
        if any(step.get("operation") == "contacts.adopt_profiles" for step in stored_plan.get("steps", ())):
            if form.get("mail_grants_present") != "yes" or form.get("task_type") != "mail":
                raise ExecutionPlanError("sink_unavailable")
            previous = _decode_editor_plan(current)  # Refuse replacing a custom multi-stage plan.
            submitted = form.getlist("mail_grant_refs") if hasattr(form, "getlist") else form.get("mail_grant_refs", [])
            from app.services.task_contact_evidence import validate_contact_grant_refs

            submitted = validate_contact_grant_refs(submitted) if submitted else ()
            if set(previous["mail_grant_refs"]) != set(submitted) and form.get("mail_grants_change_confirmed") != "yes":
                raise ExecutionPlanError("sink_unavailable")
            # Do not revalidate the old set as a prerequisite for clearing it.
            # The mail builder validates only submitted refs before preview/publication.
    plan, sources = await editor_plan(
        session, identity, form, task_id=task.id, browser_session=browser_session, creating=creating
    )
    raw = json.dumps(plan, sort_keys=True)
    claims = [*_claims(identity, task, raw), form.get("digest_period", "no")]
    if direct_publish or confirmation is not None:
        if direct_publish:
            preview = await execution_plan_service.preview(task.id, raw, session=session)
            if not preview["runnable"]:
                raise ExecutionPlanError(preview["unavailable_reasons"][0])
        else:
            try:
                confirmed = _serializer().loads(confirmation, max_age=600)
            except BadData:
                confirmed = None
            if confirmed != claims:
                raise ExecutionPlanError("preview_required")
        published = await execution_plan_service.publish(
            task.id, task.version, raw, session=session, require_runnable=True
        )
        await task_trigger_service.configure(
            task.id,
            revision=published.revision,
            expected_version=published.task_version,
            enabled=plan["trigger"]["type"] == "schedule",
            session=session,
        )
        await save_subscription(session, task.id, form)
        return None
    preview = await execution_plan_service.preview(task.id, raw, session=session)
    if not preview["runnable"]:
        raise ExecutionPlanError(preview["unavailable_reasons"][0])
    trigger = plan["trigger"]
    if trigger.get("type") == "schedule" and trigger.get("cron"):
        schedule_label = cron_to_human(trigger.get("cron"))
    else:
        schedule_label = "Разово"
    web_search = next((step for step in plan["steps"] if step["operation"] == "web.search"), None)
    web_fetch = next((step for step in plan["steps"] if step["operation"] == "web.fetch"), None)
    return {
        "confirmation": _serializer().dumps(claims),
        "sources": (
            web_fetch["parameters"]["urls"]
            if web_fetch
            else [
                (
                    f"Поиск по доступным публикациям · {PLATFORMS[source['platform']]}"
                    if source.get("query_anchor")
                    else source["name"]
                )
                for source in sources
            ]
        ),
        "scheduled": preview["scheduled"],
        "queries": (
            [web_search["parameters"]["query"]]
            if web_search
            else plan["steps"][0]
            .get("parameters", {})
            .get("collection", (plan.get("social_plan") or {}).get("collection", {}))
            .get("queries", [])
        ),
        "window": plan["steps"][0].get("parameters", {}).get("window") or (plan.get("social_plan") or {}).get("window"),
        "schedule_label": schedule_label,
        "discovery": plan["steps"][0]
        .get("parameters", {})
        .get("collection", (plan.get("social_plan") or {}).get("collection", {}))
        .get("discovery", {}),
        "personal_search": any(
            (source.get("pin") or {}).get("selection", {}).get("mode") == "user" for source in sources
        ),
        "timezone": trigger.get("timezone"),
        "analyze": any(step["operation"] in {"social.analyze", "web.analyze"} for step in plan["steps"]),
        "digest": form.get("digest_period", "no") != "no",
    }


def _decode_editor_plan(stored) -> dict:
    """Decode one stored TaskPlanRevision into editor form values; raise ValueError if unsupported."""
    from app.core.pii import decrypt_pii
    from app.services.execution_plan_contracts import parse_execution_plan

    if stored is None:
        return {}
    plan = parse_execution_plan(json.dumps(json.loads(decrypt_pii(stored.definition_encrypted))["plan"]))
    steps = plan.steps
    schedule_values = {
        "schedule_type": "cron" if plan.trigger.type == "schedule" else "once",
        "schedule_cron": plan.trigger.cron or "",
        "schedule_timezone": plan.trigger.timezone or "",
        "cron_expr": (plan.trigger.cron or "@once") if plan.trigger.type == "schedule" else "@once",
    }
    if len(steps) == 1 and steps[0].operation == "disk.list_folder":
        if not 1 <= len(plan.bindings) <= 8:
            raise ValueError("unsupported_editor_plan")
        bindings = [b.model_dump(mode="json", exclude={"name"}) for b in plan.bindings]
        keys = [disk_choice_key(b) for b in bindings]
        limit = (steps[0].parameters or {}).get("max_items")
        expected = _disk_plan(bindings, limit, plan.trigger.model_dump(mode="json"))
        if not limit or plan != parse_execution_plan(json.dumps(expected)):
            raise ValueError("unsupported_editor_plan")
        return {
            **schedule_values,
            "task_type": "documents",
            "disk_key": keys[0] if len(keys) == 1 else keys,
            "disk_limit": str(limit),
        }
    if any(step.operation.startswith("web.") for step in steps):
        operations = [step.operation for step in steps]
        if operations not in (["web.search", "web.fetch", "web.analyze"], ["web.fetch", "web.analyze"]):
            raise ValueError("unsupported_editor_plan")
        search = steps[0] if operations[0] == "web.search" else None
        fetch, analyze = steps[-2:]
        if (
            plan.bindings
            or plan.social_plan is not None
            or plan.legacy_effects is not None
            or plan.dry_run
            or fetch.name != "fetch"
            or analyze.name != "analyze"
            or (search is not None and search.name != "search")
            or dict(fetch.inputs) != ({"pages": ("search",)} if search else {})
            or dict(analyze.inputs) != {"pages": ("fetch",)}
            or any(step.on_failure != "stop" or step.bindings for step in steps)
        ):
            raise ValueError("unsupported_editor_plan")
        fetch_parameters = parse_step_parameters("web.fetch", fetch.parameters)
        analysis = parse_step_parameters("web.analyze", analyze.parameters)
        search_parameters = parse_step_parameters("web.search", search.parameters) if search else None
        mode = "urls"
        if search_parameters:
            if search_parameters.source == "exa":
                mode = "exa_and_urls" if fetch_parameters.urls else "exa"
            elif search_parameters.source == "global_web":
                mode = "global_and_urls" if fetch_parameters.urls else "global"
            else:
                mode = "both" if fetch_parameters.urls else "query"
        return {
            "task_type": "web",
            "web_mode": mode,
            "web_query": search_parameters.query if search else "",
            "web_urls": "\n".join(fetch_parameters.urls),
            "web_max_results": str(search_parameters.max_results) if search else "3",
            "web_fetch_top_n": str(search_parameters.fetch_top_n) if search else "2",
            "web_max_bytes": str(fetch_parameters.max_bytes),
            "web_timeout_seconds": str(fetch_parameters.timeout_seconds),
            "web_save_evidence": "yes" if fetch_parameters.save_evidence else "",
            "web_data_boundary": fetch_parameters.data_boundary,
            "web_scenario_id": str(analyze.scenario_id or ""),
            "scenario_id": analyze.scenario_id,
            **{f"web_target_{key}": "\n".join(items) for key, items in analysis.targets.items()},
            "web_result_hint": analysis.result_hint or "",
            **schedule_values,
        }
    if [step.operation for step in steps] == ["planner.read_calendar"]:
        work_step = steps[0]
        work_params = parse_step_parameters("planner.read_calendar", work_step.parameters)
        expected = parse_execution_plan(
            json.dumps(
                {
                    "steps": [
                        {
                            "name": work_step.name,
                            "operation": "planner.read_calendar",
                            "parameters": dict(work_step.parameters or {}),
                            "on_failure": work_step.on_failure,
                        }
                    ],
                    "trigger": plan.trigger.model_dump(mode="json"),
                    "dry_run": plan.dry_run,
                }
            )
        )
        if plan != expected:
            raise ValueError("unsupported_editor_plan")
        return {
            "task_type": "work",
            "work_scope": work_params.scope,
            "work_query": work_params.query or "",
            "work_status": work_params.status,
            "work_max_items": str(work_params.max_items),
            **schedule_values,
        }
    if [step.operation for step in steps] in (["crm.read"], ["crm.read", "disk.list_folder"]):
        crm_step = steps[0]
        crm_params = parse_step_parameters("crm.read", crm_step.parameters)
        crm_bindings = [binding for binding in plan.bindings if binding.name in crm_step.bindings]
        crm_binding_ids = [str(binding.resource_id) for binding in crm_bindings]
        expected_steps = [
            {
                "name": crm_step.name,
                "operation": "crm.read",
                "bindings": list(crm_step.bindings),
                "parameters": dict(crm_step.parameters or {}),
                "on_failure": crm_step.on_failure,
                **({"scenario_id": crm_step.scenario_id} if crm_step.scenario_id is not None else {}),
            }
        ]
        expected_bindings = [binding.model_dump(mode="json") for binding in crm_bindings]
        disk_fields = {}
        if len(steps) == 2:
            if crm_params.entity_kind != "deal" or crm_params.destination != "preview" or not crm_params.dry_run:
                raise ValueError("unsupported_editor_plan")
            bindings = [
                b.model_dump(mode="json", exclude={"name"}) for b in plan.bindings if b.name in steps[1].bindings
            ]
            keys = [disk_choice_key(b) for b in bindings]
            limit = (steps[1].parameters or {}).get("max_items")
            if not limit or not 1 <= len(keys) <= 8 or len(keys) != len(set(keys)):
                raise ValueError("unsupported_editor_plan")
            disks = _disk_plan(bindings, limit, plan.trigger.model_dump(mode="json"))
            expected_bindings.extend(disks["bindings"])
            expected_steps.append({**disks["steps"][0], "on_failure": "continue_partial"})
            disk_fields = {"crm_deal_files": "yes", "disk_key": keys, "disk_limit": str(limit)}
        expected = parse_execution_plan(
            json.dumps(
                {
                    "bindings": expected_bindings,
                    "steps": expected_steps,
                    "trigger": plan.trigger.model_dump(mode="json"),
                    "dry_run": plan.dry_run,
                }
            )
        )
        if plan != expected or not crm_binding_ids or len(set(crm_binding_ids)) != len(crm_binding_ids):
            raise ValueError("unsupported_editor_plan")
        values = {
            "task_type": "crm",
            "crm_connection_ids": crm_binding_ids,
            **disk_fields,
            "crm_entity_kind": crm_params.entity_kind,
            "crm_dedup_key": crm_params.dedup_key,
            "crm_destination": crm_params.destination,
            "crm_dry_run": "yes" if crm_params.dry_run else "no",
            "crm_max_items": str(crm_params.max_items),
            "crm_watermark": crm_params.watermark or "",
            **schedule_values,
        }
        if crm_step.scenario_id is not None:
            values["scenario_id"] = crm_step.scenario_id
            values["crm_scenario_id"] = str(crm_step.scenario_id)
        return values
    adoption_step = steps[-1] if steps and steps[-1].operation == "contacts.adopt_profiles" else None
    mail_steps = steps[:-1] if adoption_step is not None else steps
    if [step.operation for step in mail_steps] in (
        ["messages.read_connected", "messages.group_by_sender"],
        ["messages.read_connected", "messages.group_by_sender", "messages.triage"],
    ):
        steps = mail_steps
        expected_steps = [
            {"name": "read", "operation": "messages.read_connected"},
            {"name": "group", "operation": "messages.group_by_sender", "inputs": {"messages": ["read"]}},
        ]
        if steps[0].account_scope == "selected":
            expected_steps[0].update(account_scope="selected", connection_ids=list(steps[0].connection_ids))
        triage_scenario_id = ""
        triage_params_obj = None
        if len(steps) == 3:
            triage_scenario_id = steps[2].scenario_id
            triage_step_expected = {
                "name": "triage",
                "operation": "messages.triage",
                "inputs": {"threads": ["group"]},
                "scenario_id": triage_scenario_id,
            }
            if steps[2].parameters:
                triage_step_expected["parameters"] = dict(steps[2].parameters)
            expected_steps.append(triage_step_expected)
            triage_params_obj = parse_step_parameters("messages.triage", steps[2].parameters)
        if adoption_step is not None:
            if steps[0].account_scope != "selected":
                raise ValueError("unsupported_editor_plan")
            adoption_params = parse_step_parameters("contacts.adopt_profiles", adoption_step.parameters)
            expected_steps.append(
                {
                    "name": "adopt",
                    "operation": "contacts.adopt_profiles",
                    "inputs": {"messages": ["read"]},
                    "parameters": {"grant_refs": list(adoption_params.grant_refs)},
                }
            )
        expected = parse_execution_plan(
            json.dumps(
                {
                    "steps": expected_steps,
                    "trigger": plan.trigger.model_dump(mode="json"),
                    "pay_with_own_account": plan.pay_with_own_account,
                }
            )
        )
        if plan != expected:
            raise ValueError("unsupported_editor_plan")
        values = {
            "task_type": "mail",
            "mail_connection_ids": [str(cid) for cid in steps[0].connection_ids],
            **schedule_values,
        }
        if adoption_step is not None:
            values["mail_grant_refs"] = list(adoption_params.grant_refs)
            values["mail_grants_existing"] = True
        if triage_scenario_id:
            values["scenario_id"] = triage_scenario_id
            values["mail_scenario_id"] = str(triage_scenario_id)
            values["pay_with_own_account"] = "yes" if plan.pay_with_own_account else ""
            if triage_params_obj is not None:
                values["mail_allow_paid_model"] = "yes" if triage_params_obj.paid_classification_enabled() else ""
                values["mail_max_paid_calls"] = str(triage_params_obj.max_paid_calls)
                values["mail_batch_size"] = str(triage_params_obj.batch_size)
        return values
    sequences = [
        ["social.collect"],
        ["social.collect", "social.analyze"],
        ["social.collect", "social.analyze", "social.digest"],
    ]
    catalog = {key: provider for provider, (key, _) in selectable_social_capabilities().items()}
    platforms = {catalog.get(binding.capability) for binding in plan.bindings}
    if (
        [step.operation for step in steps] not in sequences
        or plan.social_plan is not None
        or plan.legacy_effects is not None
        or plan.dry_run
        or not platforms
        or None in platforms
        or any(step.parameters for step in steps[1:])
        or any(binding.name != f"source_{binding.resource_id}" for binding in plan.bindings)
    ):
        raise ValueError("unsupported_editor_plan")
    parameters = steps[0].parameters or {}
    collection = parameters.get("collection", {})
    discovery = collection.get("discovery", {})
    city = discovery.get("city") or {}
    inferred = "search_platforms" in parameters
    search_platforms = parameters.get("search_platforms") or []
    has_discovery = bool(search_platforms or discovery.get("queries"))
    disc_people = bool(discovery.get("people", True)) if has_discovery else True
    disc_communities = bool(discovery.get("communities", True)) if has_discovery else True
    ct = list(collection.get("content_types") or ["posts"])
    et = list(collection.get("engagement_types") or [])
    supported = _collection(
        collection.get("queries", []),
        collection.get("queries_match", "any"),
        discover=has_discovery,
        inferred=inferred,
        city=city,
        people=disc_people,
        communities=disc_communities,
        content_types=ct,
        engagement_types=et,
    )
    if set(parameters) - {"collection", "window", "search_platforms"} or collection != supported:
        raise ValueError("unsupported_editor_plan")
    sorted_platforms = sorted(
        platforms,
        key=lambda key: PLATFORM_ORDER.index(key) if key in PLATFORM_ORDER else 99,
    )
    platform_key = sorted_platforms[0]
    decoded_types: list[str] = []
    if has_discovery:
        if disc_people:
            decoded_types.append("user")
        if disc_communities:
            decoded_types.extend(["group", "public", "page"])

    window = parameters.get("window", {})
    return {
        "task_type": "social",
        "platform": platform_key,
        "platforms": sorted_platforms,
        "city": city.get("name", ""),
        "city_id": city.get("id", ""),
        "source_ids": [
            binding.resource_id for binding in plan.bindings if catalog[binding.capability] not in search_platforms
        ],
        "source_types": decoded_types,
        "queries": "\n".join(collection["queries"]),
        "queries_match": collection["queries_match"],
        "search_platforms": search_platforms,
        "window_type": window.get("type", ""),
        "rolling_days": window.get("days", 7),
        "start_date": window.get("start", ""),
        "end_date": window.get("end", ""),
        "scenario_id": steps[1].scenario_id if len(steps) > 1 else "",
        "collection_content_types": ct,
        "collection_engagement_types": et,
        "digest_period": "no",
        "pay_with_own_account": "yes" if plan.pay_with_own_account else "",
        **schedule_values,
    }


async def read_editor_plan(session, task, *, identity=None, detail=False) -> tuple[dict, list[dict[str, str]]]:
    """Read-only projection of a task's execution plan and bound source summaries for the card.

    ``detail`` is granted only to an actor who may edit the plan and view sources
    (see ``task_hub.may_edit_plan``). Everyone else, and any editor who cannot see
    every bound source, gets the coarse automation kind marked ``plan_readonly``:
    never source identities, search phrases or the attached scenario.
    """
    from app.core.pii import PIIError

    stored = await execution_plan_service._revision(session, task)
    if stored is None:
        return {}, []
    try:
        values = _decode_editor_plan(stored)
    except (ExecutionPlanError, PIIError, ValueError, KeyError, TypeError):
        return {"plan_readonly": "yes"}, []
    coarse = {
        "task_type": values["task_type"],
        "platform": values.get("platform", ""),
        "platforms": values.get("platforms", [values["platform"]] if values.get("platform") else []),
        "plan_readonly": "yes",
    }
    if not detail or identity is None:
        return coarse, []
    if values.get("mail_grant_refs"):
        try:
            await _require_editor_adoption_grants(session, identity, stored)
        except (ExecutionPlanError, PermissionError, ValueError):
            return coarse, []
    if values.get("scenario_id"):
        from app.services.task_chat import _may_view_scenario

        if not _may_view_scenario(identity[2]) or not _allowed("agentscenario", ActionType.VIEW):
            return coarse, []
    if "disk_key" in values:
        keys = values["disk_key"]
        folders = await _selected_disks(session, identity, keys, partial=True)
        if isinstance(keys, list) and len(folders) != len(keys):
            values["disk_missing"] = True
            values["disk_key"] = [f["disk_key"] for f in folders]
        if not folders:
            return coarse, []
        return values, [
            {"name": folder["disk_name"], "source_type_label": "Папка диска", "source_type": "disk_folder"}
            for folder in folders
        ]
    source_ids = [int(sid) for sid in (values.get("source_ids") or []) if isinstance(sid, int) and sid > 0]
    sources = await _sources(session, identity, source_ids) if source_ids else []
    if {source["id"] for source in sources} != set(source_ids):
        return coarse, []
    if values.get("task_type") == "social" and sources:
        sources = [source for source in sources if not source.get("query_anchor")]
        values["source_ids"] = [source["id"] for source in sources]
        derived_types = _derive_source_types(sources)
        if derived_types:
            values = {**values, "source_types": derived_types}
    from app.services.task_source_eligibility import source_summary

    return values, [source_summary(source["name"], source.get("source_type")) for source in sources]


async def _require_editor_adoption_grants(session, identity, stored):
    """An editable grant plan may expose opaque refs only to their current authorized actor."""
    from app.core.pii import decrypt_pii
    from app.services.task_contact_evidence import validate_plan_contact_grants

    plan = parse_execution_plan(json.dumps(json.loads(decrypt_pii(stored.definition_encrypted))["plan"]))
    for step in plan.steps:
        if step.operation == "contacts.adopt_profiles":
            await validate_plan_contact_grants(session, identity, plan, step)


async def _visible_editor_grants(session, identity, values):
    """Only return references currently authorized to this task owner; stale refs stay private."""
    from app.services.contacts.shared_profiles import ShareUnavailable, resolve_shared_contact_profile

    if not getattr(settings, "CONTACT_PROFILE_SHARING_ENABLED", False):
        return []
    connections = set(values.get("mail_connection_ids", ()))
    visible = []
    for ref in values["mail_grant_refs"]:
        try:
            grant = await resolve_shared_contact_profile(
                session, grant_id=ref, expected_workspace_id=identity[0], expected_principal_id=identity[1]
            )
        except (ShareUnavailable, PermissionError):
            continue
        if grant.get("grant_id") == ref and str(grant.get("connection_id")) in connections:
            visible.append(ref)
    return visible


async def load_editor_task(task_id, *, session=None):
    """Read only the editor's supported plan shape and protect other plans from replacement."""
    if session is None:
        async with async_session_maker() as owned_session:
            return await load_editor_task(task_id, session=owned_session)

    identity = await task_service.action_actor(session, ActionType.UPDATE)
    task = await task_service._task(session, task_id, identity)
    if task.owner_user_id != identity[1] or task.status in {"done", "cancelled"} or task.recurrence_source != "planner":
        raise PermissionError("task_update_denied")
    item = task_service.project(task)
    stored = await execution_plan_service._revision(session, task)
    values = _decode_editor_plan(stored)
    if values.get("mail_grant_refs"):
        previous = values["mail_grant_refs"]
        values["mail_grant_refs"] = await _visible_editor_grants(session, identity, values)
        if len(values["mail_grant_refs"]) != len(previous):
            values["mail_grants_stale"] = True
    if "disk_key" in values and not (_allowed("plannertask", ActionType.VIEW) and _allowed("source", ActionType.VIEW)):
        raise PermissionError("source_view_required")
    if "disk_key" in values:
        keys = values["disk_key"]
        if isinstance(keys, list) and not await _selected_disks(session, identity, keys):
            values["disk_missing"] = True
    if values.get("task_type") == "social":
        source_ids = [int(sid) for sid in (values.get("source_ids") or []) if isinstance(sid, int) and sid > 0]
        if source_ids:
            sources = await _sources(session, identity, source_ids)
            if {s["id"] for s in sources} != set(source_ids):
                raise ValueError("resource_unavailable")
            sources = [source for source in sources if not source.get("query_anchor")]
            values["source_ids"] = [source["id"] for source in sources]
            derived_types = _derive_source_types(sources)
            if derived_types:
                values = {**values, "source_types": derived_types}
    from app.services.digest.subscriptions import for_task

    subscription = await for_task(session, task.id)
    values["digest_period"] = subscription.period if subscription and subscription.is_active else "no"
    return item, values


def editor_trigger(form):
    cron_expr = (form.get("cron_expr") or "").strip()
    schedule = form.get("schedule_type")
    if schedule is None and cron_expr:
        if cron_expr == "@once":
            return {"type": "once"}
        return {"type": "schedule", "cron": cron_expr, "timezone": form.get("schedule_timezone", "").strip()}
    schedule = schedule or "once"
    if schedule == "once":
        return {"type": "once"}
    if schedule not in {"daily", "weekdays", "cron"}:
        raise ValueError("invalid_schedule")
    if schedule == "cron":
        cron = (form.get("schedule_cron") or cron_expr).strip()
    else:
        clock = time.fromisoformat(form.get("schedule_time", ""))
        if clock.second or clock.microsecond or clock.tzinfo:
            raise ValueError("invalid_schedule")
        days = "1-5" if schedule == "weekdays" else "*"
        cron = f"{clock.minute} {clock.hour} * * {days}"
    return {"type": "schedule", "cron": cron, "timezone": form.get("schedule_timezone", "").strip()}


async def save_inline_plan_if_changed(session, task_id: int, form, *, browser_session=None) -> bool:
    """Persist inline automation/search/schedule edits from the main task edit form if changed."""
    from app.core.pii import decrypt_pii

    identity = await task_service.action_actor(session, ActionType.UPDATE)
    task = await task_service._task(session, task_id, identity, lock=True)
    stored = await execution_plan_service._revision(session, task)
    if stored is None:
        return False
    # These inputs and their schedule are edited together in the automation wizard.
    # A pre-existing browser tab may still submit the old generic inline flag.
    if form.get("task_type") in ("crm", "mail"):
        return False
    if form.get("task_type") == "documents":
        projected, _ = await read_editor_plan(session, task, identity=identity, detail=True)
        if projected.get("disk_missing") and form.get("remove_unavailable") != "yes":
            if (
                form.getlist("disk_key") == projected["disk_key"]
                and form.get("disk_limit") == projected["disk_limit"]
                and editor_trigger(form) == editor_trigger(projected)
            ):
                return False
            raise ValueError("disk_removal_required")
    old_def = json.loads(decrypt_pii(stored.definition_encrypted))
    if any(step.get("operation") == "contacts.adopt_profiles" for step in old_def["plan"].get("steps", ())):
        raise ExecutionPlanError("sink_unavailable")
    await save_subscription(session, task.id, form)
    current_raw = json.dumps(old_def["plan"], sort_keys=True)
    plan, _ = await editor_plan(session, identity, form, task_id=task.id, browser_session=browser_session)
    new_raw = json.dumps(plan, sort_keys=True)
    old_parsed = parse_execution_plan(current_raw)
    new_parsed = parse_execution_plan(new_raw)
    if new_parsed == old_parsed:
        return False

    old_meta = old_def.get("revision_meta") if isinstance(old_def.get("revision_meta"), dict) else {}
    old_sids = [step.scenario_id for step in old_parsed.steps if step.scenario_id is not None]
    new_sids = [step.scenario_id for step in new_parsed.steps if step.scenario_id is not None]
    actor_user = get_current_user()
    actor_username = str(getattr(actor_user, "username", "") or "")
    methodology_overrides = None
    revision_meta: dict = {
        "source": "plan_edit",
        "is_task_override": False,
        "actor_user_id": identity[1],
        "actor_username": actor_username,
    }
    social = form.get("task_type") == "social"
    if social and old_sids != new_sids:
        raise ValueError("invalid_scenario")
    if old_meta.get("is_task_override") and old_sids and old_sids == new_sids:
        old_scenarios = (old_def.get("methodology") or {}).get("scenarios") or {}
        sid = int(old_sids[-1])
        if str(sid) in old_scenarios:
            methodology_overrides = {sid: old_scenarios[str(sid)]}
            revision_meta["is_task_override"] = True
            revision_meta["source"] = "task_override"

    preview = await execution_plan_service.preview(task.id, new_raw, session=session)
    if not preview["runnable"]:
        raise ExecutionPlanError(preview["unavailable_reasons"][0])
    published = await execution_plan_service.publish(
        task.id,
        task.version,
        new_raw,
        session=session,
        require_runnable=True,
        methodology_overrides=methodology_overrides,
        revision_meta=revision_meta,
    )
    await task_trigger_service.configure(
        task.id,
        revision=published.revision,
        expected_version=published.task_version,
        enabled=plan["trigger"]["type"] == "schedule",
        session=session,
    )
    return True


async def mail_plan(session, identity, form):
    if not _allowed("unifiedmessage", ActionType.VIEW):
        raise PermissionError("message_view_denied")
    from app.services.execution_plan_contracts import Step
    from app.services.task_run_correspondence import account_scope

    raw = form.getlist("mail_connection_ids") if hasattr(form, "getlist") else form.get("mail_connection_ids")
    if raw is None and "mail_connection_ids" not in form and "mail_select" not in form:
        # Legacy programmatic adapters can pin a single saved-metadata account, never all or a journal.
        accounts = await account_scope(
            session, identity[0], identity[1], Step(name="read", operation="messages.read_connected")
        )
        raw = [accounts[0]["id"]] if len(accounts) == 1 and not accounts[0].get("history_pin") else []
    if (
        not isinstance(raw, (list, tuple))
        or not 1 <= len(raw) <= 100
        or any(not re.fullmatch(r"[1-9][0-9]{0,9}", str(value)) or int(value) > 2147483647 for value in raw)
    ):
        raise ValueError("mail_connection_required")
    ids = [int(value) for value in raw]
    if len(set(ids)) != len(ids):
        raise ValueError("mail_connection_required")
    read = {"name": "read", "operation": "messages.read_connected", "account_scope": "selected", "connection_ids": ids}
    raw_refs = form.getlist("mail_grant_refs") if hasattr(form, "getlist") else form.get("mail_grant_refs", [])
    refs = ()
    if raw_refs:
        from app.services.task_contact_evidence import validate_contact_grant_refs

        if (
            form.get("mail_grants_present") != "yes"
            or not getattr(settings, "CONTACT_PROFILE_SHARING_ENABLED", False)
            or not all(_allowed("contact", action) for action in (ActionType.VIEW, ActionType.UPDATE))
        ):
            raise ExecutionPlanError("sink_unavailable")
        refs = validate_contact_grant_refs(raw_refs)
    read_step = Step(**{**read, "connection_ids": tuple(ids)})
    if refs:
        await account_scope(session, identity[0], identity[1], read_step, direct_mail_only=True)
    else:
        await account_scope(session, identity[0], identity[1], read_step)
    steps = [
        read,
        {"name": "group", "operation": "messages.group_by_sender", "inputs": {"messages": ["read"]}},
    ]
    raw_scenario = (
        str(form.get("mail_scenario_id", "") or "").strip()
        if "mail_scenario_id" in form
        else str(form.get("scenario_id", "") or "").strip()
    )
    paid_triage_approved = False
    if raw_scenario:
        if not raw_scenario.isdigit() or int(raw_scenario) <= 0:
            raise ExecutionPlanError("invalid_scenario_binding")
        triage_step: dict = {
            "name": "triage",
            "operation": "messages.triage",
            "inputs": {"threads": ["group"]},
            "scenario_id": int(raw_scenario),
        }
        allow_paid_raw = str(form.get("mail_allow_paid_model", "") or "").strip().lower()
        allow_paid_checked = allow_paid_raw in {"1", "true", "yes", "on"}
        raw_max_calls = str(form.get("mail_max_paid_calls", "") or "").strip()
        raw_batch_size = str(form.get("mail_batch_size", "") or "").strip()
        if allow_paid_checked:
            if not raw_max_calls.isdigit() or int(raw_max_calls) <= 0:
                raise ExecutionPlanError("invalid_triage_paid_cap")
            triage_params_raw: dict = {
                "allow_paid_model": True,
                "max_paid_calls": int(raw_max_calls),
            }
            if raw_batch_size:
                if not raw_batch_size.isdigit():
                    raise ExecutionPlanError("invalid_triage_paid_cap")
                triage_params_raw["batch_size"] = int(raw_batch_size)
            validated_triage = parse_step_parameters("messages.triage", triage_params_raw)
            triage_step["parameters"] = {
                "allow_paid_model": validated_triage.allow_paid_model,
                "max_paid_calls": validated_triage.max_paid_calls,
                "batch_size": validated_triage.batch_size,
            }
            paid_triage_approved = validated_triage.paid_classification_enabled()
        steps.append(triage_step)
    if refs:
        steps.append(
            {
                "name": "adopt",
                "operation": "contacts.adopt_profiles",
                "inputs": {"messages": ["read"]},
                "parameters": {"grant_refs": list(refs)},
            }
        )
    plan_payload = {
        "bindings": [],
        "steps": steps,
        "trigger": editor_trigger(form),
    }
    if paid_triage_approved:
        plan_payload["pay_with_own_account"] = True
    if refs:
        from app.services.task_contact_evidence import validate_plan_contact_grants

        compiled = parse_execution_plan(json.dumps(plan_payload))
        await validate_plan_contact_grants(session, identity, compiled, compiled.steps[-1])
    return plan_payload, [{"name": f"Переписка · выбрано аккаунтов: {len(ids)}"}]


async def work_plan(session, identity, form):
    """Build a strictly read-only `planner.read_calendar` execution plan for TaskKind.WORK."""
    raw_scope = str(form.get("work_scope", "mine") or "mine").strip().lower()
    raw_status = str(form.get("work_status", "open") or "open").strip().lower()
    raw_query = str(form.get("work_query", "") or "").strip() or None
    raw_max = str(form.get("work_max_items", "25") or "25").strip()
    try:
        max_items = int(raw_max)
    except ValueError:
        raise ExecutionPlanError("invalid_step_parameters") from None

    params = parse_step_parameters(
        "planner.read_calendar",
        {
            "scope": raw_scope,
            "query": raw_query,
            "status": raw_status,
            "max_items": max_items,
        },
    )
    plan_payload = {
        "steps": [
            {
                "name": "read_work",
                "operation": "planner.read_calendar",
                "parameters": params.model_dump(mode="json", exclude_none=True),
            }
        ],
        "trigger": editor_trigger(form),
    }
    parse_execution_plan(json.dumps(plan_payload))
    scope_labels = {
        "mine": "Мои задачи планировщика",
        "team": "Задачи команды",
        "calendar": "Календарь рабочего пространства",
    }
    return plan_payload, [{"name": scope_labels.get(params.scope, "Планировщик")}]


async def crm_plan(session, identity, form):
    """Build a connector-gated ``crm.read`` execution plan from editor form & optional CRM scenario."""
    from app.integrations.catalog import CATALOG_VERSION
    from app.integrations.catalog.crm_gate import CRM_PROVIDERS
    from app.integrations.task_resource_pins import WorkspaceConnectionPin
    from app.models import WorkspaceConnection
    from app.services.connections.visibility import hidden_providers
    from app.services.task_parameters import crm_parameters_from_scenario

    rows = list(
        await session.scalars(
            select(WorkspaceConnection)
            .where(
                WorkspaceConnection.tenant_id == identity[0],
                WorkspaceConnection.owner_user_id == identity[1],
                WorkspaceConnection.provider_id.in_(CRM_PROVIDERS - await hidden_providers(session, identity[1])),
                WorkspaceConnection.is_active.is_(True),
                WorkspaceConnection.state == "verified",
                WorkspaceConnection.schema_version == CATALOG_VERSION,
            )
            .order_by(WorkspaceConnection.id)
        )
    )
    if not rows:
        raise ExecutionPlanError("crm_connector_required")

    rows_by_id = {row.id: row for row in rows}
    raw_selected = (
        form.getlist("crm_connection_ids") if hasattr(form, "getlist") else (form.get("crm_connection_ids") or [])
    )
    if isinstance(raw_selected, str):
        raw_selected = [raw_selected] if raw_selected.strip() else []
    selected_ids: list[int] = []
    for item in raw_selected:
        text = str(item or "").strip()
        if not text:
            continue
        if not text.isdigit() or int(text) not in rows_by_id:
            raise ExecutionPlanError("select_resource")
        cid = int(text)
        if cid in selected_ids:
            raise ExecutionPlanError("select_resource")
        selected_ids.append(cid)
    if not selected_ids:
        # Only a legacy programmatic scenario expansion can supply an implicit single portal.
        if len(rows) == 1 and not hasattr(form, "getlist") and "crm_select" not in form and form.get("crm_scenario_id"):
            selected_ids = [rows[0].id]
        else:
            raise ExecutionPlanError("select_resource")
    if hasattr(form, "getlist") or "crm_select" in form:
        from app.integrations.bitrix24.crm_read import resolve_gate

        if not resolve_gate().permitted:
            raise ExecutionPlanError("crm_read_not_released")
    selected = [rows_by_id[cid] for cid in selected_ids]

    raw_scenario = (
        str(form.get("crm_scenario_id", "") or "").strip()
        if "crm_scenario_id" in form
        else str(form.get("scenario_id", "") or "").strip()
    )
    scenario = None
    if raw_scenario:
        if not raw_scenario.isdigit() or int(raw_scenario) <= 0:
            raise ExecutionPlanError("invalid_scenario_binding")
        scenario = await session.scalar(
            select(AgentScenario).where(
                AgentScenario.id == int(raw_scenario),
                AgentScenario.tenant_id == identity[0],
                AgentScenario.is_active.is_(True),
            )
        )
        if scenario is None or getattr(scenario, "task_type", None) != "crm":
            raise ExecutionPlanError("invalid_scenario_binding")

    overrides: dict = {}
    if str(form.get("crm_entity_kind", "") or "").strip():
        overrides["entity_kind"] = str(form.get("crm_entity_kind")).strip()
    if str(form.get("crm_dedup_key", "") or "").strip():
        overrides["dedup_key"] = str(form.get("crm_dedup_key")).strip()
    if str(form.get("crm_destination", "") or "").strip():
        overrides["destination"] = str(form.get("crm_destination")).strip()
    raw_max = str(form.get("crm_max_items", "") or "").strip()
    if raw_max:
        if not raw_max.isdigit():
            raise ExecutionPlanError("invalid_step_parameters")
        overrides["max_items"] = int(raw_max)
    raw_watermark = str(form.get("crm_watermark", "") or "").strip()
    if raw_watermark:
        overrides["watermark"] = raw_watermark

    if "crm_dry_run" in form or str(form.get("crm_dry_run_present", "") or "").strip():
        raw_dry = str(form.get("crm_dry_run", "") or "").strip().lower()
        overrides["dry_run"] = raw_dry in {"1", "true", "yes", "on"}

    if scenario is not None:
        scenario_scope = scenario.scope if isinstance(scenario.scope, dict) else {}
        scenario_crm = scenario_scope.get("crm") if isinstance(scenario_scope.get("crm"), dict) else {}
        scenario_mode = str(scenario_scope.get("crm_mode") or "").strip().lower()
        is_readonly_scenario = str(
            scenario_crm.get("destination") or ""
        ).strip().lower() == "preview" or scenario_mode in {"duplicates", "birthdays", "deals_digest"}
        effective_overrides = dict(overrides)
        if scenario_crm.get("entity_kind"):
            effective_overrides.pop("entity_kind", None)
        if is_readonly_scenario:
            # Server-side lock: read-only R2 scenarios can never be diverted into contact_core writes
            # even if the browser submits default form fields or unchecks crm_dry_run.
            effective_overrides["destination"] = "preview"
            effective_overrides["dry_run"] = True
            if scenario_mode in {"birthdays", "deals_digest"} and scenario_crm.get("dedup_key"):
                effective_overrides.pop("dedup_key", None)
        crm_params = crm_parameters_from_scenario(
            scenario,
            connection_id=selected[0].id,
            overrides=effective_overrides or None,
        )
    else:
        raw_params = {
            "connection": selected[0].id,
            "entity_kind": overrides.get("entity_kind", "contact"),
            "dedup_key": overrides.get("dedup_key", "email"),
            "destination": overrides.get(
                "destination", "contact_core" if overrides.get("entity_kind", "contact") == "contact" else "preview"
            ),
            "dry_run": overrides.get("dry_run", True),
            "max_items": overrides.get("max_items", 200),
        }
        if "watermark" in overrides:
            raw_params["watermark"] = overrides["watermark"]
        crm_params = parse_step_parameters("crm.read", raw_params)

    capability_id = CRM_ENTITY_CAPABILITY.get(crm_params.entity_kind)
    if capability_id is None:
        raise ExecutionPlanError("invalid_step_parameters")

    bindings = []
    binding_names = []
    for idx, row in enumerate(selected, start=1):
        bname = "crm" if idx == 1 else f"crm_{idx}"
        binding_names.append(bname)
        pin = WorkspaceConnectionPin.from_connection(row)
        bindings.append(
            {
                "name": bname,
                "capability": capability_id,
                "resource_id": row.id,
                "credential_pin": asdict(pin),
            }
        )

    step_payload: dict = {
        "name": "crm_read",
        "operation": "crm.read",
        "bindings": binding_names,
        "parameters": crm_params.model_dump(mode="json"),
        "on_failure": "continue_partial" if len(selected) > 1 else "stop",
    }
    if scenario is not None:
        step_payload["scenario_id"] = scenario.id

    plan_payload = {
        "bindings": bindings,
        "steps": [step_payload],
        "trigger": editor_trigger(form),
    }
    return plan_payload, [{"name": row.label or row.account_key} for row in selected]


async def _search_resource(session, identity, task_id, provider):
    """Keep stable storage and authorization for a task without persisting search text."""
    if not _allowed("source", ActionType.CREATE):
        raise PermissionError("source_create_required")
    if type(task_id) is not int or task_id <= 0:
        raise ValueError("select_resource")
    tenant_id, actor_id = identity[:2]
    platform = await session.scalar(
        select(Platform)
        .where(
            Platform.platform_type == dynamic_social_capabilities()[provider][1].platform_type,
            Platform.is_active.is_(True),
        )
        .order_by(Platform.id)
        .limit(1)
    )
    if platform is None:
        raise ValueError("resource_unavailable")
    external_id = f"discovery:{actor_id}:{task_id}"
    grant = None
    if provider == "telegram":
        grant = await _active_actor_telegram_grant(session, identity)
        if grant is None:
            raise ValueError("telegram_grant_required")
        external_id += f":{grant['grant_id']}:{grant['authorization_revision']}"
    row = await session.scalar(
        select(Source)
        .where(Source.tenant_id == tenant_id, Source.platform_id == platform.id, Source.external_id == external_id)
        .with_for_update()
    )
    if row is None:
        fields = dict(
            session=session,
            platform_id=platform.id,
            tenant_id=tenant_id,
            source_type=SourceType.SEARCH,
            external_id=external_id,
            name=f"Поиск · {PLATFORMS[provider]}",
        )
        if grant:
            row = await create_telegram_for_actor(**fields, actor_id=actor_id, grant=grant)
        else:
            row = await Source.objects.create(**fields, params={"mode": "auto"}, owner_user_id=actor_id, is_active=True)
    elif (
        row.source_type != SourceType.SEARCH
        or row.owner_user_id != actor_id
        or not row.is_active
        or row.lane_private
        or row.owner_card_id is not None
        or row.owner_task_id is not None
        or (row.params or {}).get("query")
    ):
        raise ValueError("resource_unavailable")
    if grant:
        await _reuse_named_source(session, row, actor_id, grant=grant)
    choices = await _sources(session, identity, [row.id])
    if len(choices) != 1 or not choices[0]["query_anchor"] or choices[0]["platform"] != provider:
        raise ValueError("resource_unavailable")
    if provider == "vk" and choices[0]["pin"]["selection"]["mode"] != "user":
        raise ValueError("population_auth_required")
    return choices[0]


async def save_subscription(session, task_id, form):
    # Missing setting on older/inline forms preserves the subscription. The
    # P22-T54-owned inline template is intentionally untouched by this task.
    if "digest_period" not in form:
        return
    from app.services.digest.subscriptions import configure

    await configure(
        session,
        task_id,
        form.get("digest_period"),
        timezone_name=form.get("schedule_timezone") or settings.SCHEDULER_TIMEZONE,
    )
