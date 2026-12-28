"""Collect public VK matches through the canonical run's admitted source."""

from functools import partial
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.models import Source
from app.services.collection.context import platform_name
from app.services.collection.intent import parse_collection_intent, platform_collection
from app.services.collection.population import PopulationError, preview_population
from app.services.social.vk_task_access import vk_task_access_scope
from app.services.task_run_operations import StepOutput
from app.types import SourceType

# Bound the outbound fan-out independently of the content limit for each wall.
# A full page is surfaced as limited coverage.
_WALL_SEARCH_PAGE = 20


def _public_feed(source, external_id, source_type, *, pin, query=None):
    """Attribute stored items to the authorized source without changing it."""
    feed = SimpleNamespace(
        id=source.id,
        tenant_id=source.tenant_id,
        platform_id=source.platform_id,
        platform=source.platform,
        name=source.name,
        external_id=external_id,
        source_type=source_type,
        params={"query": query} if query is not None else {},
        last_checked=None,
    )
    return feed, pin


def _collection_intent(context, step):
    if step.parameters is not None:
        return parse_collection_intent({"collection": platform_collection(step.parameters, "vk")})
    if context.plan.social_plan is not None:
        return parse_collection_intent({"collection": context.plan.social_plan.get("collection")})
    return parse_collection_intent({})


async def collect_vk_discovery(session, context, step, inputs, resources, *, read):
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
        pin = selection.vk_access
        if pin is None or pin in anchors:
            continue
        source = await session.scalar(
            select(Source)
            .where(Source.id == selection.resource_id, Source.tenant_id == context.tenant_id)
            .options(selectinload(Source.platform))
        )
        if source is not None and platform_name(source) == "vk":
            anchors[pin] = resource, source

    if not anchors:
        raise TaskStepUnavailable("vk_discovery_source_required")

    output, coverage = {}, []
    for pin, (resource, source) in anchors.items():

        async def read_feed(external_id, source_type, *, query=None):
            try:
                result = await read(
                    session,
                    context,
                    step,
                    inputs,
                    (resource,),
                    derived=partial(
                        _public_feed, external_id=external_id, source_type=source_type, pin=pin, query=query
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

        async def search_posts():
            # Public post search also works when VK restricts people/community
            # search to personal access. The collection path expands post comments
            # and evaluates each resulting thread under the same phrase filter.
            lane = "vk_post_search"
            searched = 0
            for phrase in intent.queries:
                if batch and batch.reason:
                    break
                if await read_feed("search", SourceType.SEARCH, query=phrase):
                    searched += 1
            if intent.queries:
                status = "done" if searched == len(intent.queries) else "unavailable"
                coverage.append(
                    {
                        "source_id": source.id,
                        "lane": lane,
                        "status": "pending" if batch and batch.reason else status,
                        "count": searched,
                    }
                )

        # In a bounded run a directory alone can spend every request. Keep
        # completed phrase feeds in the checkpoint while directory pages resume.
        if batch:
            await search_posts()

        for kind, enabled, source_type in (
            ("person", discovery.people, SourceType.USER),
            ("community", discovery.communities, SourceType.GROUP),
        ):
            if not enabled or (batch and batch.reason):
                continue
            lane = f"vk_{kind}_search"
            if pin.mode != "user":
                coverage.append({"source_id": source.id, "lane": lane, "status": "unavailable"})
                continue
            if batch:
                if any(not batch.left(key) for key in ("requests", "scanned", "saved")):
                    batch.reason = "more"
                    coverage.append({"source_id": source.id, "lane": lane, "status": "pending"})
                    break
                batch.discovery_key = f"{step.name}:{source.id}"
            city = discovery.city
            try:
                with vk_task_access_scope(
                    pin, tenant_id=context.tenant_id, actor_id=resource.actor_id, canonical_read=True
                ):
                    matches = await preview_population(
                        tenant_id=context.tenant_id,
                        platform_key="vk",
                        owner_user_id=resource.actor_id,
                        kinds=[kind],
                        queries=list(discovery.queries),
                        queries_match=discovery.queries_match,
                        city_name=city.name if city and city.id is None else None,
                        city_id=city.id if city else None,
                        limit=_WALL_SEARCH_PAGE,
                    )
            except TaskStepUnavailable as error:
                # Only a known paging boundary preserves the earlier feeds.
                # Auth, policy and provider failures still fail the step.
                if not batch or batch.reason not in ("more", "unknown") or str(error) != "social_collection_limit":
                    raise
                coverage.append({"source_id": source.id, "lane": lane, "status": "pending"})
                break
            except PopulationError as error:
                if getattr(context, "scheduled_task_id", None) is not None:
                    code = "social_collection_unavailable"
                    if error.code == "api_5":
                        code += ":vk_selected_authorization_error"
                    raise TaskStepUnavailable(code, provider="vk", connection_id=pin.credential_id) from None
                coverage.append({"source_id": source.id, "lane": lane, "status": "unavailable"})
                continue
            if matches["city_ambiguous"]:
                coverage.append({"source_id": source.id, "lane": lane, "status": "unavailable"})
                continue
            if getattr(context, "scheduled_task_id", None) is not None and matches.get("limited"):
                raise TaskStepUnavailable("social_collection_limit", provider="vk", connection_id=pin.credential_id)
            entities = matches["entities"]
            # The collector checks the visibility of automatically found walls
            # and filters restricted posts before expanding their comments.
            collected = 0
            for entity in entities if batch else entities[:_WALL_SEARCH_PAGE]:
                if batch and batch.reason:
                    break
                if await read_feed(entity["external_id"], source_type):
                    collected += 1
            limited = matches.get("limited", len(entities) >= _WALL_SEARCH_PAGE)
            status = "done" if collected == len(entities) and not limited else "unavailable"
            coverage.append(
                {
                    "source_id": source.id,
                    "lane": lane,
                    "status": "pending" if batch and batch.reason else status,
                    "count": collected,
                    "limited": limited,
                }
            )

        if not batch:
            await search_posts()

    return StepOutput(
        [list(position) for position in output],
        len(output),
        references=tuple(output.values()),
        coverage=tuple(coverage),
    )
