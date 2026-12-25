"""Preview historical collection lanes and ensure lanes for admitted runs.

The operator preview is pure. Only the worker needs to create missing
lanes while running an existing schedule.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.collection.intent import (
    COLLECTION_JOB_TYPES,
    CollectionIntentError,
    apply_collection,
    collection_error_message,
)
from app.services.collection.planner import QuerySourceSpec, SourceRef, query_source_spec
from app.services.collection.schedule_sources import (
    add_schedule_sources,
    get_schedule_sources,
    lock_source_owner,
    schedule_workspace,
)
from app.services.collection.source_deletion import valid_source_row_id

# The `sources.source_type` value of a workspace-level search source — the only
# kind of source a lane may replace.
SEARCH_SOURCE_TYPE = "search"

# The lane column arrives with migration 0108; without it a lane cannot be
# stored at all, so the migration refuses instead of writing half a schema.
SCHEMA_HINT = "run alembic upgrade head (0108) first"


class LaneMigrationError(RuntimeError):
    """The task cannot be migrated into task-scoped lanes."""


def _held_lane(source: Any) -> bool:
    """A card-owned or orphaned private lane is never a shared schedule input."""
    return getattr(source, "owner_card_id", None) is not None or (
        getattr(source, "lane_private", False) and getattr(source, "owner_task_id", None) is None
    )


def _reuse_refusal(source: Any, task_id: int) -> str | None:
    if _held_lane(source):
        return "private source unavailable"
    owner = getattr(source, "owner_task_id", None)
    if owner is not None and (not valid_source_row_id(owner) or owner != task_id):
        return f"source {source.id} belongs to task {owner}"
    return None


@dataclass(frozen=True)
class LinkedSource:
    """A source already linked to the task, normalised like the planner does."""

    source_id: int
    platform: str
    source_type: str
    external_id: str
    owner_task_id: int | None = None

    @classmethod
    def from_source(cls, source: Any) -> "LinkedSource":
        if _held_lane(source):
            raise LaneMigrationError("private source unavailable")
        ref = SourceRef.from_source(source)
        owner = getattr(source, "owner_task_id", None)
        return cls(
            source_id=ref.source_id,
            platform=ref.platform,
            source_type=ref.source_type,
            external_id=ref.external_id,
            owner_task_id=int(owner) if owner is not None else None,
        )


@dataclass(frozen=True)
class LaneMigrationPlan:
    """What the migration would do. Nothing is written while a plan exists."""

    task_id: int
    task_name: str
    tenant_id: int
    platform: str
    lane_specs: list[QuerySourceSpec] = field(default_factory=list)
    collection_block: dict[str, Any] = field(default_factory=dict)
    keep_source_ids: list[int] = field(default_factory=list)
    retire_source_ids: list[int] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def plan_lane_migration(
    task: Any,
    *,
    queries: list[str],
    content_types: list[str],
    limit: int,
    city: str | None,
    city_mode: str,
    date_from: str | None,
    date_to: str | None,
    retire_source_ids: list[int],
    platform: str | None,
) -> LaneMigrationPlan:
    """Plan the lanes of an existing task. Pure: no database, no writes.

    `task` is the task row with its linked sources (and their platforms)
    loaded — the CLI prefetches them. Refusals are explicit: a task that never
    collects, an empty query list, an unresolvable platform and a retirement
    that would touch another task's lane all raise :class:`LaneMigrationError`.
    """
    task_id = int(task.id)
    job_type = str(getattr(task, "job_type", "") or "")
    if job_type not in COLLECTION_JOB_TYPES:
        raise LaneMigrationError(
            f"task job type '{job_type}' never collects; expected one of {', '.join(COLLECTION_JOB_TYPES)}"
        )

    phrases = _dedupe_phrases(queries)
    if not phrases:
        raise LaneMigrationError("no queries given: a lane needs at least one search phrase")

    linked = [LinkedSource.from_source(source) for source in (getattr(task, "sources", None) or [])]
    resolved_platform, inferred = _resolve_platform(platform, linked)

    warnings: list[str] = []
    if inferred:
        warnings.append(f"platform inferred from the task's linked sources: {resolved_platform}")

    retire_ids = _validate_retirements(task_id, linked=linked, requested=retire_source_ids)

    keep: list[int] = []
    retiring = set(retire_ids)
    for source in linked:
        if source.source_id in retiring:
            continue
        if source.owner_task_id is not None and source.owner_task_id != task_id:
            # Another task's lane is never linked here: it would be collected twice.
            warnings.append(f"source {source.source_id} is the lane of task {source.owner_task_id} and stays unlinked")
            continue
        if source.owner_task_id is None and source.source_type == SEARCH_SOURCE_TYPE:
            warnings.append(
                f"legacy search source {source.source_id} stays linked; "
                f"retire it with --retire-source {source.source_id}"
            )
        keep.append(source.source_id)

    block = _collection_block(
        task,
        phrases=phrases,
        content_types=content_types,
        limit=limit,
        city=city,
        city_mode=city_mode,
        date_from=date_from,
        date_to=date_to,
    )
    lane_specs = [query_source_spec(task_id=task_id, platform=resolved_platform, query=phrase) for phrase in phrases]

    return LaneMigrationPlan(
        task_id=task_id,
        task_name=str(getattr(task, "name", "") or ""),
        tenant_id=int(task.tenant_id),
        platform=resolved_platform,
        lane_specs=lane_specs,
        collection_block=block,
        keep_source_ids=keep,
        retire_source_ids=retire_ids,
        warnings=warnings,
    )


async def _lock_lane_claim(db: AsyncSession, task_id: int, tenant_id: int) -> None:
    """Recheck a dispatched attempt after discovery and before writing any lane."""
    from app.jobs.progress import ProgressStopped, current_claim
    from app.models.managers.job_manager import JobManager
    from app.models.scheduling.job import Job

    claim = current_claim()
    if claim is None:
        # Direct callers still require the workspace, source and link grants.
        return
    if (
        claim.tenant_id != tenant_id
        or claim.agent_task_id != task_id
        or claim.job_type not in COLLECTION_JOB_TYPES
        or claim.task_run_id is not None
    ):
        raise ProgressStopped()
    # Finalization can already hold Job while waiting for the schedule.
    # Never wait in the opposite order. Hold this generation through commit.
    live = (
        select(Job.id)
        .where(
            *JobManager._claim_predicates(Job, claim),
            Job.status == "running",
            Job.task_run_id.is_(None),
            Job.initiated_by_user_id.is_not_distinct_from(claim.initiated_by_user_id),
        )
        .with_for_update(read=True, skip_locked=True)
    )
    if await db.scalar(live) is None:
        raise ProgressStopped()


@asynccontextmanager
async def _lane_session(task_id: int, tenant_id: int, *, dry_run: bool = False) -> AsyncIterator[AsyncSession]:
    """Lock before matching so a competing import observes the committed links."""
    from app.core.database import async_session_maker

    if not valid_source_row_id(task_id) or not valid_source_row_id(tenant_id):
        raise ValueError("Invalid task or workspace ID")
    try:
        async with async_session_maker.begin() as db:
            if dry_run:
                from app.tasks.schedule_storage import require_schedule_storage

                schedule_workspace(task_id, tenant_id)
                await require_schedule_storage(db)
            elif await lock_source_owner(db, task_id, tenant_id=tenant_id) is None:
                raise LaneMigrationError(f"task {task_id} not found in this workspace")
            else:
                await _lock_lane_claim(db, task_id, tenant_id)
            yield db
    except DBAPIError as error:
        if "owner_task_id" in str(error):
            raise LaneMigrationError(SCHEMA_HINT) from error
        raise


async def _locked_lane_candidates(
    db: AsyncSession, tenant_id: int, platform_id: int, external_ids: Sequence[str], source_ids: Sequence[int] = ()
):
    """After the workspace and task locks, hold the selected identities through linking."""
    from app.models import Source

    if not external_ids and not source_ids:
        return []
    return (
        await db.scalars(
            select(Source)
            .where(
                Source.tenant_id == tenant_id,
                Source.platform_id == platform_id,
                or_(Source.external_id.in_(external_ids), Source.id.in_(source_ids)),
            )
            .order_by(Source.id)
            .with_for_update()
        )
    ).all()


def _brief(text: Any, limit: int = 120) -> str:
    """One bounded, single-line operator fragment."""
    return " ".join(str(text or "").split())[:limit]


@dataclass(frozen=True)
class QueryLaneOutcome:
    """One query lane's fate in an ensure pass. `missing` writes nothing."""

    external_id: str
    query: str
    action: str  # created | reused | refused | missing
    source_id: int | None = None
    reason: str | None = None  # bounded refusal reason


@dataclass(frozen=True)
class QueryLanesResult:
    """What an ensure pass did — or would do, in a dry run."""

    outcomes: tuple[QueryLaneOutcome, ...] = ()
    created_source_ids: tuple[int, ...] = ()
    reused_source_ids: tuple[int, ...] = ()
    # m2m links written this pass; a re-run with everything linked writes none.
    linked_source_ids: tuple[int, ...] = ()
    # Bounded reports: `refused` names another task's lane, `missing` the
    # phrases still without a lane (a dry run's answer).
    refused: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()


async def ensure_query_lanes(
    task: Any,
    specs: Sequence[QuerySourceSpec],
    *,
    platform: str,
    dry_run: bool = False,
    owner_user_id: int | None = None,
) -> QueryLanesResult:
    """Make sure the task's query lanes exist and are linked. Idempotent.

    An existing workspace row with the spec's external id is
    reused, never duplicated; a lane owned by another task is refused, never
    taken; nothing is ever deleted; a dry run writes nothing and reports the
    phrases still without a lane. Link state is checked under the admission
    lock when writing, so a steady-state re-run performs no writes at all.

    `owner_user_id` is the member a newly created lane collects with; None means
    the lane is service-credential only. It is never defaulted to the workspace
    owner.
    """
    task_id = task.id
    platform_key = " ".join(str(platform or "").split()).lower()
    if not platform_key:
        raise LaneMigrationError("no platform given: a query lane needs one")

    from app.models import Platform, Source
    from app.types import SourceType

    async with _lane_session(task_id, task.tenant_id, dry_run=dry_run) as db:
        platform_row = await Platform.objects.filter(session=db, platform_type=platform_key).first()
        if platform_row is None:
            raise LaneMigrationError(f"platform '{platform_key}' is not configured")

        external_ids = [spec.external_id for spec in specs]
        if not dry_run:
            rows = await _locked_lane_candidates(db, task.tenant_id, platform_row.id, external_ids)
        else:
            rows = await Source.objects.filter(
                session=db,
                tenant_id=int(task.tenant_id),
                platform_id=platform_row.id,
                external_id__in=external_ids,
            )
        by_external = {row.external_id: row for row in rows}
        # Steady-state runs do not require link-write permission.
        linked = set() if dry_run else set(await get_schedule_sources(task_id, session=db))

        outcomes: list[QueryLaneOutcome] = []
        created: list[int] = []
        reused: list[int] = []
        refused: list[str] = []
        missing: list[str] = []
        to_link: list[int] = []
        for spec in specs:
            common = {"external_id": spec.external_id, "query": spec.query}
            if (
                not valid_source_row_id(spec.owner_task_id)
                or spec.owner_task_id != task_id
                or spec.platform != platform_key
            ):
                reason = f"{_brief(spec.query)}: spec belongs to another task or platform"
                refused.append(reason)
                outcomes.append(QueryLaneOutcome(**common, action="refused", reason=reason))
                continue
            row = by_external.get(spec.external_id)
            if row is not None:
                refusal = _reuse_refusal(row, task_id)
                if refusal is None and row.source_type != SourceType.SEARCH:
                    refusal = "source is not a search lane"
                if refusal is not None:
                    reason = f"{_brief(spec.query)}: {refusal}"
                    refused.append(reason)
                    outcomes.append(QueryLaneOutcome(**common, action="refused", reason=reason))
                    continue
                reused.append(int(row.id))
                if not dry_run and int(row.id) not in linked:
                    to_link.append(int(row.id))
                outcomes.append(QueryLaneOutcome(**common, action="reused", source_id=int(row.id)))
                continue
            if dry_run:
                # The stage-B contract: a query source is created only outside
                # a dry run; the note reports the phrases with no lane yet.
                missing.append(spec.query)
                outcomes.append(QueryLaneOutcome(**common, action="missing"))
                continue
            lane = await Source.objects.create(
                session=db,
                platform_id=platform_row.id,
                name=spec.name,
                source_type=SourceType.SEARCH,
                external_id=spec.external_id,
                params=dict(spec.params),
                owner_task_id=task_id,
                is_active=True,
                owner_user_id=int(owner_user_id) if isinstance(owner_user_id, int) and owner_user_id > 0 else None,
            )
            created.append(int(lane.id))
            to_link.append(int(lane.id))
            outcomes.append(QueryLaneOutcome(**common, action="created", source_id=int(lane.id)))

        if to_link:
            await add_schedule_sources(task_id, to_link, session=db)

        return QueryLanesResult(
            outcomes=tuple(outcomes),
            created_source_ids=tuple(created),
            reused_source_ids=tuple(reused),
            linked_source_ids=tuple(to_link),
            refused=tuple(refused),
            missing=tuple(missing),
        )


def _dedupe_phrases(queries: Sequence[str]) -> list[str]:
    """Phrases as the parser normalises them: one space, case-insensitive key."""
    result: list[str] = []
    seen: set[str] = set()
    for query in queries or []:
        phrase = " ".join(str(query or "").split())
        key = phrase.casefold()
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(phrase)
    return result


def _resolve_platform(platform: str | None, linked: Sequence[LinkedSource]) -> tuple[str, bool]:
    """The platform of the lanes: the explicit one, else the linked sources'.

    Returns the platform and whether it was inferred. Sources that span several
    platforms do not agree on one: the caller has to say which one the lanes
    belong to.
    """
    explicit = " ".join(str(platform or "").split()).lower()
    if explicit:
        return explicit, False
    found = {source.platform for source in linked if source.platform}
    if len(found) == 1:
        return found.pop(), True
    if not found:
        raise LaneMigrationError("cannot infer the platform: pass --platform")
    raise LaneMigrationError(f"the task's sources span several platforms ({', '.join(sorted(found))}): pass --platform")


def _validate_retirements(task_id: int, *, linked: Sequence[LinkedSource], requested: Sequence[int]) -> list[int]:
    """Only a legacy workspace-level search source of this task may be retired."""
    by_id = {source.source_id: source for source in linked}
    result: list[int] = []
    for raw_id in requested or []:
        source_id = int(raw_id)
        source = by_id.get(source_id)
        if source is None:
            raise LaneMigrationError(f"source {source_id} is not linked to task {task_id}")
        if source.owner_task_id is not None:
            if source.owner_task_id != task_id:
                raise LaneMigrationError(f"source {source_id} is the lane of another task and cannot be retired")
            raise LaneMigrationError(f"source {source_id} is a lane of task {task_id} and cannot be retired")
        if source.source_type != SEARCH_SOURCE_TYPE:
            raise LaneMigrationError(f"source {source_id} is not a search source and cannot be retired")
        if source_id not in result:
            result.append(source_id)
    return result


def _collection_block(
    task: Any,
    *,
    phrases: list[str],
    content_types: list[str],
    limit: int,
    city: str | None,
    city_mode: str,
    date_from: str | None,
    date_to: str | None,
) -> dict[str, Any]:
    """The canonical collection block, composed through the shared writer.

    The task's own block is the base, so settings this tool does not manage
    (discovery, comment limits, engagement types) survive the migration. The
    managed keys are overwritten with the given values.
    """
    existing = (getattr(task, "payload", None) or {}).get("collection")
    if existing is not None and not isinstance(existing, Mapping):
        raise LaneMigrationError("the task's collection block is not an object")
    raw: dict[str, Any] = dict(existing or {})
    raw["content_types"] = list(content_types)
    raw["limit"] = int(limit)
    raw["queries"] = list(phrases)
    if city:
        raw["city"] = {"name": city, "mode": city_mode}
    if date_from or date_to:
        raw["date_window"] = {"start": date_from, "end": date_to}
    try:
        payload = apply_collection({}, raw, job_type=str(task.job_type))
    except CollectionIntentError as error:
        raise LaneMigrationError(collection_error_message(str(error))) from error
    return dict(payload["collection"])
