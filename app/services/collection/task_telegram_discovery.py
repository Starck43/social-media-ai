"""Collect Telegram discovery matches through the canonical run's admitted source."""

from __future__ import annotations

from functools import partial
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.models import Source
from app.services.collection.context import platform_name
from app.services.collection.intent import parse_collection_intent, platform_collection
from app.services.collection.population import PopulationError, preview_population
from app.services.task_run_operations import StepOutput
from app.types import SourceType

_CHANNEL_SEARCH_PAGE = 20


def _derived_telegram_feed(source, external_id, source_type, *, query=None):
    """Preserve the admitted Telegram source grant pin while targeting a discovered peer."""
    params = dict(source.params or {})
    if external_id and str(external_id).strip() and str(external_id).strip() != str(source.external_id):
        params["_derived_external_id"] = str(external_id).strip()
    else:
        params.pop("_derived_external_id", None)
    if query is not None:
        params["query"] = query
    else:
        params.pop("query", None)
    feed = SimpleNamespace(
        id=source.id,
        tenant_id=source.tenant_id,
        owner_user_id=getattr(source, "owner_user_id", None),
        platform_id=source.platform_id,
        platform=source.platform,
        name=source.name,
        external_id=source.external_id,
        source_type=source_type,
        params=params,
        last_checked=None,
    )
    return feed, None


def _collection_intent(context, step):
    if step.parameters is not None:
        return parse_collection_intent({"collection": platform_collection(step.parameters, "telegram")})
    if context.plan.social_plan is not None:
        return parse_collection_intent({"collection": context.plan.social_plan.get("collection")})
    return parse_collection_intent({})


async def collect_telegram_discovery(session, context, step, inputs, resources, *, read):
    from app.services.task_run_worker import TaskStepUnavailable
    from app.services.task_search_batches import current_batch

    batch = current_batch.get()

    intent = _collection_intent(context, step)
    discovery = intent.discovery
    if not discovery.queries or not (discovery.people or discovery.communities):
        return None

    anchors = {}
    for resource in resources:
        selection = resource.selection
        pin = selection.telegram_grant
        if pin is None or pin in anchors:
            continue
        source = await session.scalar(
            select(Source)
            .where(Source.id == selection.resource_id, Source.tenant_id == context.tenant_id)
            .options(selectinload(Source.platform))
        )
        if source is not None and platform_name(source) == "telegram":
            anchors[pin] = resource, source

    if not anchors:
        return None

    output, coverage = {}, []
    for _pin, (resource, source) in anchors.items():

        async def read_feed(external_id, source_type, *, query=None):
            try:
                result = await read(
                    session,
                    context,
                    step,
                    inputs,
                    (resource,),
                    derived=partial(
                        _derived_telegram_feed,
                        external_id=external_id,
                        source_type=source_type,
                        query=query,
                    ),
                )
            except TaskStepUnavailable:
                if getattr(context, "scheduled_task_id", None) is not None:
                    raise
                return False
            coverage.extend(result.coverage)
            for position, ref in zip(result.output, result.references, strict=True):
                output[tuple(position)] = ref
            return True

        for kind, enabled, source_type in (
            ("person", discovery.people, SourceType.USER),
            ("community", discovery.communities, SourceType.CHANNEL),
        ):
            if not enabled or (batch and batch.reason):
                continue
            if batch:
                batch.discovery_key = f"{step.name}:{source.id}"
            lane = f"telegram_{kind}_search"
            try:
                matches = await preview_population(
                    tenant_id=context.tenant_id,
                    platform_key="telegram",
                    owner_user_id=resource.actor_id,
                    grant_id=_pin.grant_id,
                    authorization_revision=_pin.authorization_revision,
                    kinds=[kind],
                    queries=list(discovery.queries),
                    queries_match=discovery.queries_match,
                    limit=_CHANNEL_SEARCH_PAGE,
                )
            except PopulationError:
                if getattr(context, "scheduled_task_id", None) is not None:
                    raise TaskStepUnavailable(
                        "social_collection_unavailable", provider="telegram", connection_id=_pin.grant_id
                    ) from None
                coverage.append({"source_id": source.id, "lane": lane, "status": "unavailable"})
                continue
            if getattr(context, "scheduled_task_id", None) is not None and matches.get("limited"):
                raise TaskStepUnavailable("social_collection_limit", provider="telegram", connection_id=_pin.grant_id)
            entities = matches["entities"]
            collected = 0
            # A person's discovery result is profile metadata, not a public
            # wall and never consent to read a private chat with that person.
            if kind == "person":
                coverage.append(
                    {
                        "source_id": source.id,
                        "lane": lane,
                        "status": "done",
                        "content": "profile_metadata_only",
                        "count": len(entities),
                        "limited": matches.get("limited", False),
                    }
                )
                continue
            for entity in entities if batch else entities[:_CHANNEL_SEARCH_PAGE]:
                if batch and batch.reason:
                    break
                if await read_feed(entity["external_id"], source_type):
                    collected += 1
            limited = matches.get("limited", len(entities) >= _CHANNEL_SEARCH_PAGE)
            status = (
                "done" if (batch and batch.reason) or (collected == len(entities) and not limited) else "unavailable"
            )
            coverage.append(
                {
                    "source_id": source.id,
                    "lane": lane,
                    "status": status,
                    "count": collected,
                    "limited": limited,
                }
            )

        lane = "telegram_post_search"
        searched = 0
        for phrase in intent.queries:
            if await read_feed(source.external_id, source.source_type, query=phrase):
                searched += 1
        if intent.queries:
            coverage.append(
                {
                    "source_id": source.id,
                    "lane": lane,
                    "status": "done" if searched == len(intent.queries) else "unavailable",
                    "count": searched,
                }
            )

    return StepOutput(
        [list(position) for position in output],
        len(output),
        references=tuple(output.values()),
        coverage=tuple(coverage),
    )
