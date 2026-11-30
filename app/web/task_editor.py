"""Form adapter for the canonical task editor's social collection branch."""

import hashlib
import json
from dataclasses import asdict
from datetime import time

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import or_, select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import get_current_user, has_permission
from app.integrations.catalog.task_capabilities import Direction, PinKind, dynamic_social_capabilities
from app.integrations.task_resource_pins import TelegramGrantPin, VKCredentialPin
from app.integrations.task_resources import ResourceSelection, ScopedResource, resolve_task_resource
from app.models import AgentScenario, Platform, Source
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import task_service
from app.services.social.connector_authorizations import AuthorizationUnavailable
from app.services.social.telegram_grant_access import source_grant_selection
from app.services.social.vk_access import parse_vk_selection
from app.services.social.vk_connections import VKConnectionDenied, connection_catalog
from app.services.task_execution_plans import execution_plan_service
from app.services.task_parameters import parse_collection_parameters
from app.services.task_run_triggers import task_trigger_service
from app.types import ActionType

PLATFORMS = {"vk": "ВКонтакте", "telegram": "Telegram"}


def _allowed(resource, action):
    return has_permission(get_current_user(), resource, action)


async def _sources(session, identity, ids=None):
    catalog = dynamic_social_capabilities()
    providers = {entry.platform_type: (provider, key, entry) for provider, (key, entry) in catalog.items()}
    query = (
        select(Source, Platform.platform_type)
        .join(Platform)
        .where(
            Source.tenant_id == identity[0],
            Source.is_active.is_(True),
            Source.owner_task_id.is_(None),
            or_(Source.owner_user_id == identity[1], Source.owner_user_id.is_(None)),
            Platform.is_active.is_(True),
            Platform.platform_type.in_(providers),
        )
        .order_by(Source.name, Source.id)
    )
    if ids is not None:
        query = query.where(Source.id.in_(ids))
    rows = (await session.execute(query)).all()
    vk_pins = []
    if any(providers[platform][0] == "vk" for _, platform in rows):
        try:
            connections = await connection_catalog(tenant_id=identity[0], actor_id=identity[1], canonical_read=True)
        except VKConnectionDenied:
            connections = {}
        candidates = [item for item in connections.get("connections", []) if item["state"] == "connected"]
        candidates.sort(key=lambda item: item["mode"] != "user")
        vk_pins = [VKCredentialPin(parse_vk_selection(item["selection"])) for item in candidates]
    options = []
    for source, platform_type in rows:
        provider, capability, entry = providers[platform_type]
        pins = vk_pins
        if entry.pin_kind == PinKind.GRANT:
            try:
                grant = source_grant_selection(source)
                pins = [TelegramGrantPin(grant.grant_id, grant.authorization_revision)]
            except (AuthorizationUnavailable, ValueError):
                continue
        for pin in pins:
            result = await resolve_task_resource(
                session,
                tenant_id=identity[0],
                actor_id=identity[1],
                capability_id=capability,
                direction=Direction.READ,
                selection=ResourceSelection(entry.kind, source.id, credential_pin=pin),
                canonical_vk=True,
            )
            if isinstance(result, ScopedResource):
                options.append(
                    {
                        "id": source.id,
                        "name": source.name,
                        "platform": provider,
                        "capability": capability,
                        "pin": asdict(pin),
                    }
                )
                break
    return options


async def editor_options():
    empty = {"platforms": {}, "sources": [], "scenarios": [], "can_create_scenario": False}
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
        scenarios = []
        can_analyze = _allowed("source", ActionType.ANALYZE) and _allowed("agentscenario", ActionType.VIEW)
        if can_analyze and sources:
            scenarios = list(
                await session.execute(
                    select(AgentScenario.id, AgentScenario.name)
                    .where(AgentScenario.tenant_id == identity[0], AgentScenario.is_active.is_(True))
                    .order_by(AgentScenario.name, AgentScenario.id)
                )
            )
    return {
        "platforms": {key: label for key, label in PLATFORMS.items() if any(s["platform"] == key for s in sources)},
        "sources": sources,
        "scenarios": scenarios,
        "can_create_scenario": can_analyze and _allowed("agentscenario", ActionType.CREATE),
        "can_digest": _allowed("digestrun", ActionType.CREATE),
    }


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


def _phrases(text, match):
    phrases = [line.strip() for line in text.splitlines() if line.strip()]
    if len(phrases) > 50 or any(len(query) > 200 for query in phrases) or match not in {"all", "any"}:
        raise ValueError("invalid_queries")
    return phrases


def _collection(queries, match, *, discover=False, city=None):
    raw = {"queries": queries, "queries_match": match}
    if discover and queries:
        raw["discovery"] = {"queries": queries, "queries_match": match, "people": True, "communities": True}
        raw["candidates"] = {"confirm": "auto"}
        if city:
            raw["discovery"]["city"] = city
    return parse_collection_parameters(raw)


async def _editor_city(identity, pin, name, selected):
    from app.services.collection.population import choose_city, city_choices, population_client
    from app.services.social.vk_access import VKSelection
    from app.services.social.vk_connections import check_canonical_read_access
    from app.services.social.vk_task_access import vk_task_access_scope

    if not name:
        if selected:
            raise ValueError("population_city_invalid")
        return [], None
    if len(name) > 120:
        raise ValueError("population_city_invalid")
    # City lookup is a directory read. Use authorized service access when available.
    api = VKSelection("api")
    authority = {"tenant_id": identity[0], "actor_id": identity[1]}
    decision = await check_canonical_read_access(api, **authority, required_methods=frozenset({"database.getCities"}))
    with vk_task_access_scope(api if decision.allowed else pin, **authority, canonical_read=True):
        choices = await city_choices(await population_client("vk"), name, owner_user_id=identity[1])
    return choices, choose_city(choices, int(selected) if selected else None)


async def editor_discovery(source_id, text, match, city, city_id):
    from app.services.collection.population import PopulationError, preview_population
    from app.services.social.vk_task_access import vk_task_access_scope

    if not _allowed("source", ActionType.VIEW):
        raise PermissionError("source_view_required")
    phrases = _phrases(text, match)
    if not phrases:
        raise ValueError("discovery_needs_phrases")
    async with async_session_maker() as session:
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        sources = await _sources(session, identity, [source_id])
    if not sources or sources[0]["platform"] != "vk":
        raise PopulationError("resource_unavailable", hint="Источник недоступен. Проверьте подключение ВКонтакте.")
    pin = parse_vk_selection(sources[0]["pin"]["selection"])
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
                kinds=["person", "community"],
                city_id=selected,
                owner_user_id=identity[1],
                queries_match=match,
            )
    return {**result, "cities": choices, "city_id": selected, "city_ambiguous": bool(choices and not selected)}


async def social_plan(session, identity, form):
    platform = form.get("platform")
    ids = [int(value) for value in form.getlist("source_ids")]
    if not ids or len(ids) > 100 or len(set(ids)) != len(ids) or platform not in PLATFORMS:
        raise ValueError("select_resource")
    sources = await _sources(session, identity, ids)
    if len(sources) != len(ids) or any(source["platform"] != platform for source in sources):
        raise ValueError("resource_unavailable")
    match = form.get("queries_match", "any")
    queries = _phrases(form.get("queries", ""), match)
    city = None
    if platform == "vk" and (form.get("city", "").strip() or form.get("city_id")):
        from app.services.collection.population import PopulationError

        if not queries:
            raise ValueError("discovery_needs_phrases")
        name = form.get("city", "").strip()
        try:
            _, selected = await _editor_city(
                identity, parse_vk_selection(sources[0]["pin"]["selection"]), name, form.get("city_id")
            )
        except PopulationError as exc:
            raise ValueError(exc.code) from exc
        if not selected:
            raise ValueError("population_city_ambiguous")
        city = {"name": name, "id": selected}
    parameters = {"collection": _collection(queries, match, discover=platform == "vk", city=city)}
    window = form.get("window_type", "")
    if window == "rolling":
        parameters["window"] = {"type": window, "days": int(form.get("rolling_days", ""))}
    elif window == "fixed":
        parameters["window"] = {"type": window, "start": form.get("start_date"), "end": form.get("end_date")}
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
    scenario_id = form.get("scenario_id", "")
    if scenario_id:
        steps.append(
            {
                "name": "analyze",
                "operation": "social.analyze",
                "inputs": {"posts": ["collect"]},
                "scenario_id": int(scenario_id),
            }
        )
    digest = form.get("digest", "no")
    if digest == "yes" and scenario_id:
        steps.append(
            {
                "name": "digest",
                "operation": "social.digest",
                "inputs": {"analysis": ["analyze"]},
                "scenario_id": int(scenario_id),
            }
        )
    elif digest != "no":
        raise ValueError("invalid_digest")
    schedule = form.get("schedule_type", "once")
    trigger = {"type": "once"}
    if schedule in {"daily", "weekdays", "cron"}:
        if schedule == "cron":
            cron = form.get("schedule_cron", "").strip()
        else:
            clock = time.fromisoformat(form.get("schedule_time", ""))
            if clock.second or clock.microsecond or clock.tzinfo:
                raise ValueError("invalid_schedule")
            days = "1-5" if schedule == "weekdays" else "*"
            cron = f"{clock.minute} {clock.hour} * * {days}"
        trigger = {"type": "schedule", "cron": cron, "timezone": form.get("schedule_timezone", "").strip()}
    elif schedule != "once":
        raise ValueError("invalid_schedule")
    return {
        "bindings": bindings,
        "steps": steps,
        "trigger": trigger,
        "pay_with_own_account": bool(scenario_id and form.get("pay_with_own_account") == "yes"),
    }, sources


def _serializer():
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt="task-editor-plan-v1")


def _claims(identity, task, raw):
    return [*identity[:2], task.id, task.version, hashlib.sha256(raw.encode()).hexdigest()]


async def prepare_plan(session, task, form, *, confirmation=None):
    identity = await task_service.action_actor(session, ActionType.UPDATE)
    plan, sources = await social_plan(session, identity, form)
    raw = json.dumps(plan, sort_keys=True)
    claims = _claims(identity, task, raw)
    if confirmation is not None:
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
        return None
    preview = await execution_plan_service.preview(task.id, raw, session=session)
    if not preview["runnable"]:
        raise ExecutionPlanError(preview["unavailable_reasons"][0])
    trigger = plan["trigger"]
    schedule = form.get("schedule_type")
    if schedule in {"daily", "weekdays"}:
        frequency = "Каждый день" if schedule == "daily" else "По будням"
        schedule_label = f"{frequency} в {form['schedule_time']}"
    else:
        schedule_label = trigger.get("cron")
    return {
        "confirmation": _serializer().dumps(claims),
        "sources": [source["name"] for source in sources],
        "scheduled": preview["scheduled"],
        "queries": plan["steps"][0]["parameters"]["collection"]["queries"],
        "window": plan["steps"][0]["parameters"].get("window"),
        "schedule_label": schedule_label,
        "discovery": plan["steps"][0]["parameters"]["collection"]["discovery"],
        "personal_search": any(source["pin"].get("selection", {}).get("mode") == "user" for source in sources),
        "timezone": trigger.get("timezone"),
        "analyze": len(plan["steps"]) > 1,
        "digest": len(plan["steps"]) > 2,
    }


async def load_editor_task(task_id):
    """Read only the editor's supported plan shape and protect other plans from replacement."""
    from app.core.pii import decrypt_pii
    from app.services.execution_plan_contracts import parse_execution_plan

    async with async_session_maker() as session:
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        task = await task_service._task(session, task_id, identity)
        if (
            not await task_service._can_edit(session, task, identity)
            or task.status in {"done", "cancelled"}
            or task.recurrence_source != "planner"
        ):
            raise PermissionError("task_update_denied")
        item = task_service.project(task)
        stored = await execution_plan_service._revision(session, task)
        if stored is None:
            return item, {}
        plan = parse_execution_plan(json.dumps(json.loads(decrypt_pii(stored.definition_encrypted))["plan"]))
    steps = plan.steps
    sequences = [
        ["social.collect"],
        ["social.collect", "social.analyze"],
        ["social.collect", "social.analyze", "social.digest"],
    ]
    catalog = {key: provider for provider, (key, _) in dynamic_social_capabilities().items()}
    platforms = {catalog.get(binding.capability) for binding in plan.bindings}
    if (
        [step.operation for step in steps] not in sequences
        or plan.social_plan is not None
        or plan.legacy_effects is not None
        or plan.dry_run
        or len(platforms) != 1
        or None in platforms
        or any(step.parameters for step in steps[1:])
        or any(binding.name != f"source_{binding.resource_id}" for binding in plan.bindings)
    ):
        raise ValueError("unsupported_editor_plan")
    parameters = steps[0].parameters or {}
    collection = parameters.get("collection", {})
    discovery = collection.get("discovery", {})
    city = discovery.get("city") or {}
    supported = _collection(
        collection.get("queries", []),
        collection.get("queries_match", "any"),
        discover=platforms == {"vk"} and bool(discovery.get("queries")),
        city=city,
    )
    if set(parameters) - {"collection", "window"} or collection != supported:
        raise ValueError("unsupported_editor_plan")
    window = parameters.get("window", {})
    return item, {
        "task_type": "social",
        "platform": platforms.pop(),
        "city": city.get("name", ""),
        "city_id": city.get("id", ""),
        "source_ids": [binding.resource_id for binding in plan.bindings],
        "queries": "\n".join(collection["queries"]),
        "queries_match": collection["queries_match"],
        "window_type": window.get("type", ""),
        "rolling_days": window.get("days", 7),
        "start_date": window.get("start", ""),
        "end_date": window.get("end", ""),
        "scenario_id": steps[1].scenario_id if len(steps) > 1 else "",
        "digest": "yes" if len(steps) > 2 else "no",
        "pay_with_own_account": "yes" if plan.pay_with_own_account else "",
        "schedule_type": "cron" if plan.trigger.type == "schedule" else "once",
        "schedule_cron": plan.trigger.cron or "",
        "schedule_timezone": plan.trigger.timezone or "",
    }
