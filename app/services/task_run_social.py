"""Canonical social reads over the existing collection and raw-content services."""

import json
import logging
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from functools import partial
from hashlib import sha256
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import selectinload

from app.models import CollectedItem, SocialSource
from app.services.monitoring.selection import SelectionScope, select_for_collection
from app.services.task_parameters import parse_step_parameters
from app.services.task_run_operations import StepOutput, date_window

logger = logging.getLogger(__name__)


def social_read_settings(plan, step, effective_at):
    """Resolve the same window and query for execution and staged retirement."""
    from app.services.task_plans import materialize_task_plan_window

    parameters = parse_step_parameters(step.operation, step.parameters) if step.parameters is not None else None
    window = parameters.window if parameters is not None else step.window
    payload = materialize_task_plan_window({"task_plan": plan.social_plan}, effective_at) if plan.social_plan else {}
    if window is None and payload:
        from app.services.task_parameters import ReadWindow

        saved_window = payload["task_plan"].get("window")
        if saved_window is not None:
            window = ReadWindow.model_validate(saved_window)
    selection_scope = (
        SelectionScope(keywords=tuple(parameters.collection.queries), match=parameters.collection.queries_match)
        if parameters is not None and parameters.collection.queries
        else None
    )
    return parameters, window, payload, selection_scope


def social_window_bounds(plan, window, effective_at):
    """Convert saved calendar dates to a half-open UTC interval for reads and retention."""
    if window is None:
        return None
    start, end = date_window(window, effective_at)
    # materialize_task_plan_window uses the saved social trigger zone. Plain
    # step windows have no such calendar and keep their UTC interpretation.
    trigger = (plan.social_plan or {}).get("trigger") or {}
    zone = ZoneInfo(trigger["timezone"]) if trigger.get("timezone") else timezone.utc
    return (
        datetime.combine(start, time.min, zone).astimezone(timezone.utc),
        datetime.combine(end + timedelta(days=1), time.min, zone).astimezone(timezone.utc),
    )


def _scheduled_dates(plan, step, effective_at):
    """Calendar bounds before applying the trigger's contiguous UTC cursor."""
    parameters, window, _, _ = social_read_settings(plan, step, effective_at)
    zone = ZoneInfo(plan.trigger.timezone or "UTC")
    local_time = effective_at.astimezone(zone)
    configured = (plan.social_plan or {}).get("window") or {}
    kind = configured.get("type") or getattr(window, "type", None)
    if window is not None:
        start, end = date_window(window, local_time)
    else:
        dates = parameters.collection.date_window if parameters is not None else None
        start = date.fromisoformat(dates["start"]) if dates and dates.get("start") else None
        end = date.fromisoformat(dates["end"]) if dates and dates.get("end") else None
        kind = "fixed" if end else "since" if start else "rolling"
        # Older query-only plans inherit the workspace's seven calendar days.
        start = start or (end or local_time.date()) - timedelta(days=6)

    lower = datetime.combine(start, time.min, zone).astimezone(timezone.utc)
    upper = datetime.combine(end + timedelta(days=1), time.min, zone).astimezone(timezone.utc) if end else None
    return lower, upper if kind == "fixed" else None, kind == "rolling"


def scheduled_search_start(plan, effective_at):
    """Freeze the first missed interval even if the failed Job is later retired."""
    return min(
        _scheduled_dates(plan, step, effective_at)[0] for step in plan.steps if step.operation == "social.collect"
    )


def _scheduled_window(context, step):
    lower, upper, rolling = _scheduled_dates(context.plan, step, context.effective_at)
    # Never clamp an existing cursor to a rolling start. The elapsed period
    # may be months longer than the lookback of today's ordinary launch.
    start = context.uncovered_at or lower
    if not rolling:
        start = max(start, lower)
    target = min(context.effective_at, datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    if upper is not None:
        target = min(target, upper)
    # Bound every step to the same chunk, even if a second fixed range
    # begins later than the earliest unfinished step.
    origin = context.uncovered_at or start
    return start, min(origin + timedelta(days=7), target), target


def _connection(selection):
    if selection.vk_access is not None:
        return {"provider": "vk", "connection_id": selection.vk_access.credential_id}
    if selection.telegram_grant is not None:
        return {"provider": "telegram", "connection_id": selection.telegram_grant.grant_id}
    return {"provider": "max", "connection_id": getattr(selection.workspace_account, "connection_id", None)}


def _collection_feed_key(collector_source, collection, *, derived_feed: bool, identity, principal_id, pin) -> str:
    raw_type = getattr(collector_source, "source_type", None)
    type_key = str(getattr(raw_type, "db_value", getattr(raw_type, "value", raw_type)) or "").lower()
    params = getattr(collector_source, "params", None) or {}
    external_id = str(params.get("_derived_external_id") or getattr(collector_source, "external_id", "") or "").strip()
    feed_query = str(params.get("query") or "").strip().casefold()
    queries = tuple(sorted({q.strip().casefold() for q in (collection.intent.queries or ()) if q and q.strip()}))
    payload = json.dumps(
        [
            "derived" if derived_feed else "source",
            identity,
            principal_id,
            collection.telegram_scope,
            pin.to_dict() if pin is not None else None,
            collection.platform,
            type_key,
            external_id,
            feed_query,
            queries,
            collection.intent.queries_match,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return sha256(payload.encode("utf-8")).hexdigest()[:24]


def _read_cursor_bounds(source_params, feed_key: str, start_dt: datetime) -> tuple[datetime | None, datetime | None]:
    from app.utils.date_parsing import universal_date_parser

    cursors = source_params.get("_collection_cursors") if isinstance(source_params, dict) else None
    entry = cursors.get(feed_key) if isinstance(cursors, dict) else None
    if not isinstance(entry, dict):
        return None, None
    covered_from = universal_date_parser(entry.get("covered_from"))
    covered_to = universal_date_parser(entry.get("covered_to"))
    if covered_from is None or covered_to is None or covered_from > covered_to:
        return None, None
    # A widened start date earlier than the recorded prefix cannot reuse `covered_to`.
    if start_dt < covered_from:
        return None, None
    return covered_from, covered_to


def _source_without_last_checked(source, params: dict):
    return SimpleNamespace(
        id=source.id,
        tenant_id=source.tenant_id,
        owner_user_id=getattr(source, "owner_user_id", None),
        platform_id=source.platform_id,
        platform=source.platform,
        name=source.name,
        external_id=source.external_id,
        source_type=source.source_type,
        params=params,
        last_checked=None,
        last_item_id=getattr(source, "last_item_id", None),
    )


def select_read_rows(rows, selection_scope):
    if selection_scope is not None:
        # A shared source can already contain a row selected by another run.
        # Evaluate the current run's scope before linking it to this receipt.
        items = [row.as_agent_item() for row in rows]
        selection = select_for_collection(
            items,
            selection_scope,
            thread=any(item.get("content_type") == "comment" for item in items),
        )
        selected = {id(item) for item in selection.selected}
        rows = [row for row, item in zip(rows, items, strict=True) if id(item) in selected]
    return rows


async def _read_sources(session, context, step, inputs, resources, *, derived=None, scheduled_bounds=None):
    from app.services.collection.context import build_collection_context, platform_name
    from app.services.monitoring.collector import ContentCollector
    from app.services.social.connector_authorizations import AuthorizationUnavailable
    from app.services.social.credentials import AuthorizationRequired
    from app.services.social.max_collection import MaxUnavailable
    from app.services.social.platform_config import PlatformConfigurationError
    from app.services.social.rate_limit import SourceRateLimited
    from app.services.social.vk_client import VKSelectedRequestError
    from app.services.social.vk_connections import VKConnectionDenied
    from app.services.social.vk_task_access import vk_task_access_scope
    from app.services.task_run_worker import TaskStepUnavailable
    from app.services.task_search_batches import current_batch

    batch = current_batch.get() if step.operation == "social.collect" else None
    preview = context.plan.effect_preview if step.operation == "social.cached" else None
    rehearsal = context.plan.effect_rehearsal if step.operation == "social.cached" else None
    if (preview is not None and not context.plan.dry_run) or (
        (preview is not None or rehearsal is not None) and len(resources) != 1
    ):
        raise TaskStepUnavailable("unsupported_execution_effects")
    parameters, window, payload, selection_scope = social_read_settings(context.plan, step, context.effective_at)
    bounds = scheduled_bounds or social_window_bounds(context.plan, window, context.effective_at)
    output, coverage = [], []
    for resource in resources:
        selection = resource.selection
        source = await session.scalar(
            select(SocialSource)
            .where(SocialSource.id == selection.resource_id, SocialSource.tenant_id == context.tenant_id)
            .options(selectinload(SocialSource.platform))
        )
        if source is None:
            raise PermissionError("resource_unavailable")
        if step.operation == "social.collect":
            payload["collection"] = dict(
                payload.get("collection") or (payload.get("task_plan") or {}).get("collection") or {}
            )
            if parameters is not None:
                from app.services.collection.intent import platform_collection

                payload["collection"] = dict(platform_collection(step.parameters, platform_name(source)))
            payload["collection"].setdefault("limit", step.max_items or 100)
            if window is not None:
                start, end = date_window(window, context.effective_at)
                payload["collection"]["date_window"] = {"start": start.isoformat(), "end": end.isoformat()}
            tg = selection.telegram_grant
            collection = build_collection_context(
                payload,
                platform=platform_name(source),
                source_id=source.id,
                telegram_scope=(
                    (context.tenant_id, resource.actor_id, tg.grant_id, tg.authorization_revision) if tg else None
                ),
            )
            if collection.intent.discovery.queries and selection_scope is None and collection.intent.queries:
                selection_scope = SelectionScope(
                    keywords=collection.intent.queries, match=collection.intent.queries_match
                )
            db_source_params = dict(source.params or {})
            db_source_last_checked = getattr(source, "last_checked", None)
            pin = selection.vk_access
            collector_source = source
            if derived is not None:
                collector_source, pin = derived(source)
            access = (
                vk_task_access_scope(
                    pin,
                    tenant_id=context.tenant_id,
                    actor_id=resource.actor_id,
                    canonical_read=True,
                    public_only=derived is not None,
                )
                if pin is not None
                else nullcontext()
            )
            from app.services.social.base import _end_of_day_if_date_only
            from app.utils.date_parsing import universal_date_parser

            original_params = collector_source.params
            params = dict(original_params or {})
            params.pop("force_refresh", None)
            raw_source_type = getattr(collector_source, "source_type", None)
            source_type_key = str(
                getattr(raw_source_type, "db_value", getattr(raw_source_type, "value", raw_source_type)) or ""
            ).lower()
            allow_source_last_checked = (
                derived is None
                and source_type_key != "search"
                and not collection.intent.queries
                and not db_source_params.get("_collection_cursors")
                and tg is None
                and (pin is None or pin.mode == "api")
            )
            start, end = collection.intent.date_window
            cursor_spec = None
            skip_collection = False
            if scheduled_bounds is not None:
                # Never trust shared source watermarks for a task's first missed
                # interval. Publish progress only once every feed has succeeded.
                params.pop("incremental_mode", None)
                params["cli_dates"] = {
                    "start_date": bounds[0].isoformat(),
                    "end_date": (bounds[1] - timedelta(milliseconds=1)).isoformat(),
                }
            elif start is not None and end is not None:
                start_dt = universal_date_parser(start)
                end_dt = _end_of_day_if_date_only(end, universal_date_parser(end))
                identity = SocialSource.objects.collection_cursor_identity(source)
                feed_key = _collection_feed_key(
                    collector_source,
                    collection,
                    derived_feed=derived is not None,
                    identity=identity,
                    principal_id=context.principal_id,
                    pin=pin,
                )
                _, cursor_to = _read_cursor_bounds(db_source_params, feed_key, start_dt)
                if cursor_to is not None:
                    effective_from = max(start_dt, cursor_to)
                elif allow_source_last_checked and db_source_last_checked is not None:
                    checked_dt = universal_date_parser(db_source_last_checked)
                    effective_from = max(start_dt, checked_dt) if checked_dt is not None else start_dt
                else:
                    effective_from = start_dt
                run_started_at = datetime.now(timezone.utc)
                right_bound = min(end_dt, run_started_at) if end_dt is not None else run_started_at
                if (end_dt is not None and start_dt > end_dt) or effective_from >= right_bound:
                    skip_collection = True
                    logger.info(
                        "collection_window_already_covered source_id=%s feed_key=%s effective_from=%s right_bound=%s",
                        source.id,
                        feed_key,
                        effective_from.isoformat(),
                        right_bound.isoformat(),
                    )
                else:
                    if effective_from > start_dt:
                        params["cli_dates"] = {
                            "start_date": effective_from.isoformat(),
                            "end_date": end_dt.isoformat() if end_dt is not None else end.isoformat(),
                        }
                    else:
                        params["cli_dates"] = {"start_date": start.isoformat(), "end_date": end.isoformat()}
                    cursor_spec = (feed_key, start_dt, right_bound, identity)
            if batch:
                feed_key = (
                    step.name
                    + ":"
                    + _collection_feed_key(
                        collector_source,
                        collection,
                        derived_feed=derived is not None,
                        identity=SocialSource.objects.collection_cursor_identity(source),
                        principal_id=context.principal_id,
                        pin=pin,
                    )
                )
                batch.positions.clear()
                batch.feed = dict(batch.cursor["feeds"].get(feed_key, {}))
                batch.replies = dict(batch.feed.pop("replies", {}))
                initial_position = dict(batch.feed)
                batch.comments_enabled = collection.includes_comments and collection.platform in ("vk", "telegram")
                batch.selection_scope = selection_scope
                if batch.feed.get("done") or batch.reason:
                    skip_collection = True
                elif not batch.left("scanned") or not batch.left("requests") or not batch.left("saved"):
                    batch.reason = "more"
                    skip_collection = True
            if skip_collection:
                result = {"selected_hashes": [], "content_hashes": [], "staged": 0, "empty": True}
            else:
                reader_options = {}
                if collection.platform == "max":
                    from app.services.social.max_collection import reader

                    reader_options["max_reader"] = await reader(
                        session, context.tenant_id, resource.actor_id, source, selection.workspace_account
                    )
                if scheduled_bounds is not None:
                    run_source = _source_without_last_checked(collector_source, params)
                    run_source.search_bounds = scheduled_bounds
                    restore_params = False
                elif not allow_source_last_checked and getattr(collector_source, "last_checked", None) is not None:
                    run_source = _source_without_last_checked(collector_source, params)
                    restore_params = False
                else:
                    collector_source.params = params
                    run_source = collector_source
                    restore_params = True
                try:
                    with access:
                        result = await ContentCollector().collect_from_source(
                            run_source,
                            analyze=False,
                            run_id=context.job_id,
                            collection_context=collection,
                            selection_scope=selection_scope,
                            report_empty=True,
                            **({"seen_items": batch.seen} if batch else {}),
                            **reader_options,
                            **({"derived_feed": True} if derived is not None else {}),
                        )
                except (
                    VKConnectionDenied,
                    VKSelectedRequestError,
                    PlatformConfigurationError,
                    AuthorizationRequired,
                    AuthorizationUnavailable,
                    SourceRateLimited,
                    MaxUnavailable,
                ) as error:
                    from app.services.task_run_worker import _bounded_step_error

                    raise TaskStepUnavailable(
                        f"social_collection_unavailable:{_bounded_step_error(error)}",
                        **(_connection(selection) if scheduled_bounds else {}),
                    ) from None
                finally:
                    if restore_params:
                        collector_source.params = original_params
                if result is None or result.get("error"):
                    raise TaskStepUnavailable(
                        "social_collection_unavailable", **(_connection(selection) if scheduled_bounds else {})
                    )
            if batch and not skip_collection:
                batch.take("saved", result.get("staged", 0))
                if batch.replies:
                    # Re-read only enough of this unconfirmed page to recover the
                    # selected parent. Seen rows cannot be staged or analyzed twice.
                    batch.feed = {**initial_position, "replies": batch.replies}
                    if batch.reason not in ("policy", "daily"):
                        batch.reason = "unknown"
                if getattr(run_source, "search_full", False):
                    batch.reason = batch.reason or "more"
                if not batch.reason:
                    batch.feed["done"] = True
                batch.cursor["feeds"][feed_key] = batch.feed
                if getattr(run_source, "task_limit", False) and not any(
                    s.operation == "social.analyze" for s in context.plan.steps
                ):
                    raise TaskStepUnavailable("social_collection_limit", **_connection(selection))
            comments = result.get("comments")
            comments_incomplete = (
                collection.platform in ("vk", "telegram")
                and collection.includes_comments
                and ((comments is None and result.get("parent_count", 0)) or (comments and comments.get("errors")))
            )
            if scheduled_bounds is not None:
                lanes = (
                    None if batch and batch.comments_enabled else comments,
                    result.get("candidates"),
                    result.get("profiles"),
                )
                if result.get("limit_reached") or any(
                    lane.get("limit_reached") or lane.get("per_post_limit_reached") for lane in lanes if lane
                ):
                    # A newest-first cap proves nothing about the older prefix.
                    # Stop before downstream work. Only the owner may continue.
                    raise TaskStepUnavailable("social_collection_limit", **_connection(selection))
                if (
                    result.get("public_coverage_limited")
                    or comments_incomplete
                    or (
                        collection.platform == "vk"
                        and collection.engagement_types
                        and result.get("parent_count")
                        and result.get("candidates") is None
                    )
                    or any(lane.get("errors") or lane.get("error_code") for lane in lanes if lane)
                ):
                    raise TaskStepUnavailable("social_collection_incomplete", **_connection(selection))
            if (
                not skip_collection
                and cursor_spec is not None
                and not context.plan.dry_run
                and not result.get("limit_reached")
                and not result.get("public_coverage_limited")
                and not comments_incomplete
            ):
                await SocialSource.objects.update_collection_cursor(
                    source.id,
                    cursor_spec[0],
                    covered_from=cursor_spec[1],
                    covered_to=cursor_spec[2],
                    expected_identity=cursor_spec[3],
                )
            # Honest "new" measure for the run card: rows actually staged by
            # this run (eligible + deduped), not new_items — the latter
            # counts fetched identities before the eligibility filter and
            # can exceed the returned/processed count on a narrowed batch.
            staged_items = result.get("staged")
            coverage.append(
                {
                    "source_id": source.id,
                    "staged_items": staged_items if type(staged_items) is int and staged_items >= 0 else None,
                }
            )
            if result.get("public_coverage_limited"):
                coverage.append(
                    {
                        "source_id": source.id,
                        "lane": "max_messages" if collection.platform == "max" else "vk_public_content",
                        "status": "unavailable",
                    }
                )
            if comments_incomplete:
                coverage.append(
                    {"source_id": source.id, "lane": f"{collection.platform}_comments", "status": "unavailable"}
                )
        query = select(CollectedItem).where(
            CollectedItem.tenant_id == context.tenant_id,
            CollectedItem.source_id == source.id,
            CollectedItem.analyze_attempts < CollectedItem.give_up_after_attempts,
            or_(CollectedItem.selection_status.is_(None), CollectedItem.selection_status == "selected"),
        )
        if step.operation == "social.collect":
            query = query.where(
                CollectedItem.content_hash.in_(result.get("selected_hashes", result.get("content_hashes", [])))
            )
        if bounds is not None:
            in_window = and_(CollectedItem.published_at >= bounds[0], CollectedItem.published_at < bounds[1])
            if step.operation == "social.collect":
                query = query.where(or_(CollectedItem.content_type == "comment", in_window))
            else:
                query = query.where(in_window)
        query = query.order_by(CollectedItem.id)
        if step.operation == "social.cached":
            query = query.limit(parameters.collection.limit if parameters is not None else step.max_items or 100)
        if rehearsal is not None:
            from hashlib import sha256

            from app.services.task_run_effect_claim import rehearsal_targets
            from app.services.task_run_effect_preview import MAX_EFFECT_PREVIEW_TEXT
            from app.services.task_run_worker import TaskRunStopped

            bounded = func.left(CollectedItem.text, MAX_EFFECT_PREVIEW_TEXT + 1)
            rows = (await session.execute(query.with_only_columns(CollectedItem.id, bounded))).all()
            items = [{"id": item_id, "text": body or ""} for item_id, body in rows]
            if any(len(item["text"]) > MAX_EFFECT_PREVIEW_TEXT for item in items):
                raise TaskRunStopped("task_step_unavailable")
            matching = await rehearsal_targets(context, source.id, items)
            targets = [(source.id, item["id"], sha256(item["text"].encode()).hexdigest()) for item in matching[:2]]
            return StepOutput(targets, len(targets))
        if preview is not None:
            from app.services.task_run_effect_preview import MAX_EFFECT_PREVIEW_TEXT, preview_keywords

            # Fetch only bounded text from the already resolved cache. A too-long row
            # invalidates the preview; a prefix must not be mistaken for the whole post.
            bounded_text = func.left(CollectedItem.text, MAX_EFFECT_PREVIEW_TEXT + 1)
            texts = list(await session.scalars(query.with_only_columns(bounded_text)))
            if any(len(value or "") > MAX_EFFECT_PREVIEW_TEXT for value in texts):
                from app.services.task_run_worker import TaskRunStopped

                raise TaskRunStopped("task_step_unavailable")
            result = await preview_keywords(preview, texts)
            return StepOutput([], result["matched"], effect_preview=result)
        # Hold selected IDs through the worker checkpoint. A racing retirement
        # either finishes first or observes this run after the checkpoint.
        # Scheduled discovery can encounter the same item via another phrase.
        # Hold its lock only after all independent staging transactions finish.
        rows = list(await session.scalars(query if scheduled_bounds else query.with_for_update(read=True)))
        rows = select_read_rows(rows, selection_scope)
        output.extend([[source.id, row.id] for row in rows])
    return StepOutput(
        output,
        len(output),
        coverage=tuple(coverage),
        references=tuple(
            {"kind": "collected", "id": item_id, "source_ids": [source_id]} for source_id, item_id in output
        ),
    )


def pinned_scenario(context, step):
    from app.models import AgentScenario
    from app.services.task_execution_plans import SCENARIO_FIELDS
    from app.services.task_run_worker import TaskRunStopped
    from app.types import LLMStrategyType

    snapshot = context.methodology.get("scenarios", {}).get(str(step.scenario_id))
    if not snapshot:
        raise TaskRunStopped("scenario_unavailable")
    values = {key: snapshot.get(key) for key in SCENARIO_FIELDS}
    if values.get("llm_strategy"):
        values["llm_strategy"] = LLMStrategyType(values["llm_strategy"])
    return AgentScenario(
        **values, tenant_id=context.tenant_id, is_active=True, output_schema=snapshot.get("output_schema")
    )


async def _retire_task_staged(
    *,
    source_id: int,
    tenant_id: int,
    completed_hashes: set[str],
    analysis_fingerprint: str | None = None,
) -> int:
    """Retire staged items covered by canonical task analysis without failing the run."""
    if not completed_hashes:
        return 0
    from app.core.database import new_session

    retire_session = new_session()
    try:
        async with retire_session.begin():
            return await CollectedItem.objects.delete_hashes(
                retire_session,
                source_id,
                list(completed_hashes),
                tenant_id=tenant_id,
                analysis_fingerprint=analysis_fingerprint,
            )
    except Exception:  # noqa: BLE001 — leftovers are swept by retention
        safe_source_id = source_id if type(source_id) is int and 0 < source_id <= 2**63 - 1 else None
        logger.warning(
            "task_staged_retirement_failed source_id=%s error_code=storage_operation_failed",
            safe_source_id,
        )
        return 0
    finally:
        await retire_session.close()


async def _record_uncovered_attempts(*, source_id: int, hashes: list[str]) -> int:
    """Increment analyze_attempts for staged items that remained uncovered."""
    if not hashes:
        return 0
    from app.core.database import new_session

    attempt_session = new_session()
    try:
        async with attempt_session.begin():
            return await CollectedItem.objects.record_attempts(attempt_session, source_id, hashes)
    except Exception:  # noqa: BLE001 — losing the count keeps retry behavior
        safe_source_id = source_id if type(source_id) is int and 0 < source_id <= 2**63 - 1 else None
        logger.warning(
            "task_staged_attempt_count_failed source_id=%s error_code=storage_operation_failed",
            safe_source_id,
        )
        return 0
    finally:
        await attempt_session.close()


async def analyze_posts(session, context, step, inputs, resources):
    from app.services.ai.analyzer import AIAnalyzer
    from app.services.task_run_worker import TaskStepUnavailable

    scenario = pinned_scenario(context, step)
    parameters = parse_step_parameters(step.operation, step.parameters)
    grouped = {}
    for upstream in inputs["posts"]:
        for source_id, item_id in upstream:
            grouped.setdefault(source_id, set()).add(item_id)
    permitted = {resource.selection.resource_id for resource in resources}
    output = []
    coverage = []
    for source_id, item_ids in grouped.items():
        if source_id not in permitted:
            raise PermissionError("resource_unavailable")
        source = await session.scalar(
            select(SocialSource)
            .where(SocialSource.id == source_id, SocialSource.tenant_id == context.tenant_id)
            .options(selectinload(SocialSource.platform))
        )
        rows = list(
            await session.scalars(
                select(CollectedItem).where(
                    CollectedItem.tenant_id == context.tenant_id,
                    CollectedItem.source_id == source_id,
                    CollectedItem.id.in_(item_ids),
                )
            )
        )
        if len(rows) != len(item_ids):
            raise TaskStepUnavailable("collected_content_unavailable")
        from app.services.task_search_batches import current_batch

        batch = current_batch.get()
        if batch:
            await batch.check()
            if len(rows) > batch.left("inputs"):
                batch.reason = "unknown"
                rows = rows[: batch.left("inputs")]
            if not rows:
                continue
            batch.take("inputs", len(rows))
        analyzer = AIAnalyzer()
        analytics = await analyzer.analyze_content(
            [row.as_agent_item() for row in rows],
            source,
            agent_scenario=scenario,
            task_payload=parameters.targets,
            billing_execution={"job_id": context.job_id, "initiated_by_user_id": context.principal_id},
        )
        if analyzer.reported_errors:
            raise TaskStepUnavailable("analysis_unavailable")
        # Honest per-source coverage for the run card: how many input items
        # were received vs actually covered by a saved analysis, and the
        # bounded coverage-limit codes when the record is incomplete.
        covered_hashes: set[str] = set()
        limit_codes: set[str] = set()
        for record in analytics:
            summary = getattr(record, "summary_data", None)
            if not isinstance(summary, dict):
                continue
            covered_hashes.update(
                value for value in (summary.get("content_hashes") or []) if isinstance(value, str) and value
            )
            metadata = summary.get("analysis_metadata")
            if isinstance(metadata, dict):
                limit_codes.update(
                    value for value in (metadata.get("coverage_limits") or []) if isinstance(value, str) and value
                )
        completed_hashes = set(getattr(analyzer, "completed_hashes", set()) or set()) | covered_hashes
        await _retire_task_staged(
            source_id=source_id,
            tenant_id=context.tenant_id,
            completed_hashes=completed_hashes,
            analysis_fingerprint=getattr(analyzer, "current_fingerprint", None),
        )
        uncovered_hashes = [
            row.content_hash
            for row in rows
            if isinstance(row.content_hash, str) and row.content_hash and row.content_hash not in completed_hashes
        ]
        if uncovered_hashes:
            await _record_uncovered_attempts(source_id=source_id, hashes=uncovered_hashes)
        input_hashes = {row.content_hash for row in rows if isinstance(row.content_hash, str) and row.content_hash}
        if batch:
            batch.analyzed += len(covered_hashes & input_hashes)
        if not analytics and input_hashes and input_hashes <= completed_hashes:
            limit_codes.add("already_analyzed")
        coverage.append(
            {
                "source_id": source_id,
                "received": len(rows),
                "covered": len(covered_hashes & input_hashes) if input_hashes else len(covered_hashes),
                "reason": ";".join(sorted(limit_codes)) or None,
            }
        )
        output.extend([[source_id, row.id] for row in analytics])
    return StepOutput(
        output,
        len(output),
        references=tuple(
            {"kind": "analysis", "id": item_id, "source_ids": [source_id]} for source_id, item_id in output
        ),
        coverage=tuple(coverage),
    )


async def build_digest(session, context, step, inputs, resources):
    from app.models import AIAnalytics, DigestRun
    from app.services.ai.analyzer import AIAnalyzer
    from app.services.ai.attempt_journal import PURPOSE_DIGEST, STAGE_DIGEST_SUMMARY, journal_scoped_attempts
    from app.services.ai.llm_client import LLMClientFactory
    from app.services.ai.output_contracts import DigestSummary, known_cost_usd, validate_output
    from app.services.ai.prompt_sanitizer import frame_untrusted_text
    from app.services.task_run_worker import TaskStepUnavailable
    from app.types import MediaType

    scenario = pinned_scenario(context, step)
    permitted = {resource.selection.resource_id for resource in resources}
    refs = {tuple(ref) for upstream in inputs["analysis"] for ref in upstream}
    if any(source_id not in permitted for source_id, _ in refs):
        raise PermissionError("resource_unavailable")
    rows = list(
        await session.scalars(
            select(AIAnalytics).where(
                AIAnalytics.tenant_id == context.tenant_id,
                AIAnalytics.id.in_([item_id for _, item_id in refs]),
                AIAnalytics.source_id.in_(permitted),
            )
        )
    )
    if {(row.source_id, row.id) for row in rows} != refs:
        raise TaskStepUnavailable("analysis_unavailable")
    if not rows:
        return StepOutput([], 0)
    model = await AIAnalyzer()._get_llm_model(agent_scenario=scenario, media_type=MediaType.TEXT)
    if model is None:
        raise TaskStepUnavailable("model_unavailable")
    prompt = scenario.summary_prompt or "Summarize the provided analysis. Return JSON with a summary string."
    from app.services.tenancy.resolver import current_daily_cost_limit, daily_cost_today

    limit = await current_daily_cost_limit()
    if limit and await daily_cost_today() >= limit:
        raise TaskStepUnavailable("daily_cost_limit")
    encoded = json.dumps([row.summary_data for row in rows], ensure_ascii=False)
    if len(encoded) > 24000:
        raise TaskStepUnavailable("digest_context_limit")
    content = frame_untrusted_text(encoded)
    from app.services.task_search_batches import current_batch

    if batch := current_batch.get():
        await batch.check()
        if len(rows) > batch.left("inputs"):
            batch.stop("unknown")
        batch.take("inputs", len(rows))
    envelope = await LLMClientFactory.create(model).analyze(
        prompt + "\n" + content,
        pydantic_model=DigestSummary,
        max_tokens=scenario.max_tokens or 500,
        personal_billing_execution={"job_id": context.job_id, "initiated_by_user_id": context.principal_id},
        personal_billing_stage=STAGE_DIGEST_SUMMARY,
    )
    await journal_scoped_attempts(
        {STAGE_DIGEST_SUMMARY: envelope}, purpose=PURPOSE_DIGEST, task_payload={"job_id": context.job_id}
    )
    summary = validate_output(envelope.get("parsed"), DigestSummary)
    digest = await DigestRun.objects.create(
        session=session,
        agent_task_id=None,
        period="custom",
        period_start=context.effective_at.date(),
        period_end=context.effective_at.date(),
        channel="web",
        status="built",
        content=summary.summary,
        llm_cost=known_cost_usd(envelope),
    )
    return StepOutput(
        [["digest", digest.id]], 1, references=({"kind": "digest", "id": digest.id, "source_ids": sorted(permitted)},)
    )


async def read_posts(session, context, step, inputs, resources):
    from app.services.task_run_worker import TaskStepUnavailable

    if step.operation != "social.collect" or getattr(context, "scheduled_task_id", None) is None:
        return await _read_posts(session, context, step, inputs, resources, read=_read_sources)

    start, end, target = _scheduled_window(context, step)
    if start >= end:
        result = StepOutput([], 0)
    else:
        result = await _read_posts(
            session,
            context,
            step,
            inputs,
            resources,
            read=partial(_read_sources, scheduled_bounds=(start, end)),
        )
        if not result.coverage:
            raise TaskStepUnavailable("social_collection_unavailable")
        for item in result.coverage:
            if item.get("status") == "unavailable" or item.get("limited"):
                selection = next(r.selection for r in resources if r.selection.resource_id == item["source_id"])
                code = "social_collection_limit" if item.get("limited") else "social_collection_incomplete"
                raise TaskStepUnavailable(code, **_connection(selection))
        ids = {item_id for _, item_id in result.output}
        if ids:
            locked = await session.scalars(
                select(CollectedItem.id)
                .where(CollectedItem.tenant_id == context.tenant_id, CollectedItem.id.in_(ids))
                .with_for_update(read=True)
            )
            if set(locked) != ids:
                raise TaskStepUnavailable("collected_content_unavailable")
    from app.services.task_search_batches import current_batch

    batch = current_batch.get()
    if batch and batch.reason:
        # No contiguous time range is proven by a partial page. In particular,
        # project_job_status must not advance a paused schedule past that page.
        return result
    marker = {
        "lane": "scheduled_search",
        "status": "pending" if end < target else "done",
        "covered_to": end.isoformat(),
    }
    _, upper, _ = _scheduled_dates(context.plan, step, context.effective_at)
    if upper is not None and end == upper:
        marker["exhausted"] = True
    return replace(result, coverage=(*result.coverage, marker))


async def _read_posts(session, context, step, inputs, resources, *, read):
    from app.services.task_run_worker import TaskStepUnavailable

    if step.operation == "social.cached" and context.plan.effect_preview is not None:
        return await _read_sources(session, context, step, inputs, resources)

    output, references, coverage = [], [], []
    search = (step.parameters or {}).get("search_platforms") if step.operation == "social.collect" else None
    for resource in resources:
        if search is not None:
            selection = resource.selection
            provider = "vk" if selection.vk_access is not None else "telegram" if selection.telegram_grant else "max"
            if provider in search:
                # The authorized anchor carries no feed or phrase. Discovery reads it once per phrase.
                continue
        try:
            result = await read(session, context, step, inputs, (resource,))
        except TaskStepUnavailable:
            if getattr(context, "scheduled_task_id", None) is not None or step.on_failure != "continue_partial":
                raise
            coverage.append({"source_id": resource.selection.resource_id, "status": "unavailable"})
        else:
            output.extend(result.output)
            references.extend(result.references)
            coverage.extend(result.coverage)
            coverage.append(
                {
                    "source_id": resource.selection.resource_id,
                    "status": "done",
                    "count": result.count,
                }
            )
    if step.operation == "social.collect":
        from app.services.collection.task_telegram_discovery import collect_telegram_discovery
        from app.services.collection.task_vk_discovery import collect_vk_discovery

        vk_resources = tuple(resource for resource in resources if resource.selection.vk_access is not None)
        tg_resources = tuple(resource for resource in resources if resource.selection.telegram_grant is not None)
        discovery_batches = []
        if vk_resources and (search is None or "vk" in search):
            discovery_batches.append(
                await collect_vk_discovery(session, context, step, inputs, vk_resources, read=read)
            )
        if tg_resources and (search is None or "telegram" in search):
            discovery_batches.append(
                await collect_telegram_discovery(session, context, step, inputs, tg_resources, read=read)
            )
        for discovered in discovery_batches:
            if discovered is not None:
                coverage.extend(discovered.coverage)
                for ref, position in zip(discovered.references, discovered.output, strict=True):
                    if position not in output:
                        output.append(position)
                        references.append(ref)
    return StepOutput(output, len(output), references=tuple(references), coverage=tuple(coverage))
