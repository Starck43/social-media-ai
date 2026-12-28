import asyncio
import logging
from typing import Any, Optional

from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.models import Platform, Source
from app.services.ai.analyzer import AIAnalyzer
from app.services.social.factory import get_social_client
from app.services.social.rate_limit import SourceRateLimited
from app.types import NotificationType, SourceType
from app.utils.collected_content import _build_permalink, build_staged_rows

# Try to import notification service
try:
    from app.services.notifications.messenger import messenger_service
    from app.services.notifications.service import notify

    NOTIFICATIONS_AVAILABLE = True
except ImportError:
    NOTIFICATIONS_AVAILABLE = False

logger = logging.getLogger(__name__)

_PARENT_CONTEXT_TEXT_LIMIT = 16_000
_PARENT_CONTEXT_TRUNCATION_MARKER = "\n… [parent text truncated]"


def _parent_context_snapshot(post: dict[str, Any]) -> dict[str, Any] | None:
    """Copy only bounded, JSON-safe parent fields needed to understand a comment."""
    external_id = post.get("external_id") or post.get("id")
    if external_id is None or not str(external_id).strip():
        return None
    text = str(post.get("text") or "")
    if len(text) > _PARENT_CONTEXT_TEXT_LIMIT:
        body_limit = _PARENT_CONTEXT_TEXT_LIMIT - len(_PARENT_CONTEXT_TRUNCATION_MARKER)
        text = text[:body_limit] + _PARENT_CONTEXT_TRUNCATION_MARKER
    date = post.get("published_at") or post.get("date") or post.get("created_at")
    if hasattr(date, "isoformat"):
        date = date.isoformat()
    elif date is not None and type(date) not in (str, int, float, bool):
        date = str(date)
    if isinstance(date, str):
        date = date[:100]
    platform = post.get("platform")
    author = post.get("author")
    if isinstance(author, dict):
        bounded_author = {}
        for key, value in author.items():
            if key not in {"id", "name", "username", "url"} or type(value) not in (str, int, float, bool):
                continue
            bounded_author[key] = value[:500] if isinstance(value, str) else value
        author = bounded_author
    else:
        author = None
    permalink = post.get("permalink") or post.get("url")
    return {
        "external_id": str(external_id)[:255],
        "platform": str(platform)[:50] if platform is not None else None,
        "text": text,
        "date": date,
        "permalink": permalink[:500] if isinstance(permalink, str) else None,
        "author": author,
    }


def _attach_parent_context(posts: list[dict[str, Any]], comments: list[Any]) -> None:
    """Attach deterministic first-seen parent snapshots before thread selection."""
    parents: dict[tuple[str, str], dict[str, Any]] = {}
    for post in posts:
        if not isinstance(post, dict):
            continue
        snapshot = _parent_context_snapshot(post)
        if snapshot is None:
            continue
        key = (str(snapshot.get("platform") or ""), snapshot["external_id"])
        parents.setdefault(key, snapshot)
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        parent_external_id = comment.get("parent_external_id")
        if parent_external_id is None:
            continue
        key = (str(comment.get("platform") or ""), str(parent_external_id))
        parent = parents.get(key)
        if parent is not None:
            comment["parent_context"] = dict(parent)


def _collection_summary(context: Any) -> dict | None:
    """A bounded task-collection summary, never the task payload itself."""
    summary = getattr(context, "summary", None)
    if not callable(summary):
        return None
    try:
        value = summary()
    except Exception:  # noqa: BLE001 - metadata must not fail a collection
        return None
    return value if isinstance(value, dict) else None


def _city_scope(context: Any) -> Any:
    """The task's city preference as a selection scope, if one is configured."""
    intent = getattr(context, "intent", None)
    city = getattr(intent, "city", None)
    discovery_city = getattr(getattr(intent, "discovery", None), "city", None)
    if city is None and discovery_city is None:
        return None
    from app.services.monitoring.selection import CITY_REQUIRE, CityScope

    raw_city_id = getattr(discovery_city, "id", None) if discovery_city is not None else None
    city_id = raw_city_id if type(raw_city_id) is int and raw_city_id > 0 else None
    try:
        if city is not None:
            return CityScope(name=city.name, mode=city.mode, city_id=city_id)
        return CityScope(name=discovery_city.name, mode=CITY_REQUIRE, city_id=city_id)
    except Exception:  # noqa: BLE001 - a malformed city must not fail a collection
        logger.warning("collection_city_invalid error_code=city_invalid")
        return None


def _profiles_report(city_scope: Any, profiles: Any, supported: bool) -> dict | None:
    """Enrichment evidence: what was asked and what the platform could answer."""
    if city_scope is None:
        return None
    report = profiles.summary() if profiles is not None else {}
    report["city"] = city_scope.name
    report["mode"] = city_scope.mode
    report["supported"] = supported
    if profiles is None:
        report["error_code"] = "profiles_operation_failed" if supported else "profiles_unsupported"
    return report


def _city_preview(selection_result: Any, city_scope: Any) -> dict | None:
    """How the city layer decided this batch; `None` when no city is configured."""
    if city_scope is None:
        return None
    from app.services.monitoring.selection import CITY_MISMATCH, CITY_UNKNOWN

    return {
        "name": city_scope.name,
        "mode": city_scope.mode,
        "matched": getattr(selection_result, "city_matched", 0),
        "unknown": selection_result.count(CITY_UNKNOWN),
        "mismatch": selection_result.count(CITY_MISMATCH),
    }


def _dry_run_preview(content: list[dict], limit: int = 10, text_limit: int = 300) -> list[dict]:
    """A bounded, offline preview of a rehearsal batch.

    Only the fields an operator needs to judge relevance; the full text stays
    in the platform response and is never persisted or logged by this path.
    """
    rows: list[dict] = []
    for item in content[:limit]:
        date = item.get("date") or item.get("published_at")
        author = item.get("author") if isinstance(item.get("author"), dict) else None
        rows.append(
            {
                "external_id": item.get("external_id") or item.get("id"),
                "date": date.isoformat() if hasattr(date, "isoformat") else date,
                "author": author,
                "text": (item.get("text") or "")[:text_limit],
                "permalink": item.get("permalink"),
            }
        )
    return rows


class ContentCollector:
    """Service for collecting content from social media sources"""

    def __init__(self):
        self.analyzer = AIAnalyzer()

    async def _count_new_items(self, content: list[dict], source: Source) -> int:
        """How many of `content` this source has never handed us before.

        Delegates to the dedup module, which is the only place that knows about
        all three places a hash can be recorded (analysed, staged, collected
        inline). Over-reporting is recoverable — the run looks busier than it
        was — while under-reporting would claim there was nothing to do when
        there was.
        """
        from app.services.ai.dedup import count_new_items

        return await count_new_items(content, source.id)

    async def _stage_items(
        self,
        content: list[dict],
        source: Source,
        run_id: Optional[int],
        *,
        durable: bool = False,
        selection: dict[str, tuple[str, str | None]] | None = None,
        raise_on_error: bool = False,
    ) -> int:
        """Park a fetched batch in `collected_items` as the durable copy.

        Called on *every* collection, analysis inline or not. Staging used to be
        the alternative to analysing, which made the raw copy exist only in the
        one case nobody wanted it in: a collect run that analysed inline kept
        its batch in a local variable for the length of one LLM call, so a
        crashed worker, a timeout or an outage left nothing behind. Written
        first and deleted only once an analysis has saved a result, the table is
        a write-ahead copy — which is the only reason it can promise "a failed
        analysis keeps the content for a retry".

        Telegram collection requests strict durable admission; errors propagate
        before inline analysis. `raise_on_error` applies the same rule to other
        platforms when a run-scoped identity may be claimed only after staging.
        Returns the number of rows written. The run's hash ledger lives on the
        call's result, not here, so it outlives the rows themselves.
        """
        from app.core.database import new_session
        from app.models import CollectedItem

        # Telegram must not acknowledge a fetched cursor before durable admission.
        if durable:
            from app.services.monitoring.staging import admit_telegram_items

            return await admit_telegram_items(content, source, run_id=run_id, selection=selection)
        rows = [
            row
            for row in build_staged_rows(content, source, run_id, selection=selection)
            if row.get("selection_status") in ("selected", "needs_review")
        ]
        if not rows:
            return 0

        session = new_session()
        try:
            async with session.begin():
                written = await CollectedItem.objects.store_items(session, rows)
                await CollectedItem.objects.merge_reaction_people(session, rows)
                if raise_on_error:
                    await CollectedItem.objects.confirm_stored_items(session, rows)
        except Exception:  # noqa: BLE001 — legacy callers retain best-effort staging
            logger.warning("collector_staging_failed error_code=storage_operation_failed")
            if raise_on_error:
                raise
            return 0
        finally:
            await session.close()
        logger.info(f"Staged {written} raw items for source {source.id} (run {run_id})")
        return written

    async def _retire_staged(self, source: Source, analytics: list) -> int:
        """Drop the raw rows whose content these analyses have actually saved.

        An `AIAnalytics` row carries `summary_data["content_hashes"]` — the items
        it covers. Retiring by exactly those hashes is what makes "delete only
        after a successful save" true rather than approximately true: an analysis
        that covered one day of a three-day batch retires that day and leaves the
        other two staged, instead of the whole batch being declared consumed.

        Never raises: the rows left behind are swept by the retention pass.
        """
        from app.core.database import new_session
        from app.models import CollectedItem
        from app.services.ai.dedup import analysed_hashes

        hashes = analysed_hashes(analytics) | set(getattr(self.analyzer, "completed_hashes", set()))
        if not hashes:
            return 0

        session = new_session()
        try:
            async with session.begin():
                removed = await CollectedItem.objects.delete_hashes(
                    session,
                    source.id,
                    hashes,
                    tenant_id=source.tenant_id,
                    analysis_fingerprint=getattr(self.analyzer, "current_fingerprint", None),
                )
        except Exception as e:  # noqa: BLE001 — leftovers are swept by retention
            logger.warning("collector_retirement_failed error_code=storage_operation_failed")
            return 0
        finally:
            await session.close()
        logger.info(f"Retired {removed} analysed raw item(s) for source {source.id}")
        return removed

    async def _expand_comments(
        self,
        content: list[dict],
        client: Any,
        context: Any,
        selection_scope: Any,
    ) -> Any:
        """Read comments for the posts a comment-enabled task may expand.

        The adapter comes from the per-source context, so a platform without
        comment support reports the warning the context already carries instead
        of attempting a call. Fetch failures are counted per post inside the
        expansion: the post batch is the deliverable, comments are an addition.
        """
        from app.services.collection.comments import CommentBudget, expand_comments

        capabilities = getattr(context, "capabilities", None)
        build_adapter = getattr(context, "adapter", None)
        if capabilities is None or not getattr(capabilities, "comments", False) or not callable(build_adapter):
            return None
        adapter = build_adapter(client)
        if adapter is None or not hasattr(adapter, "fetch_comments"):
            return None
        intent = context.intent
        return await expand_comments(
            content,
            adapter.fetch_comments,
            budget=CommentBudget(intent.comments.max_per_post, intent.comments.total),
            scope=selection_scope,
        )

    async def _expand_candidates(
        self,
        content: list[dict],
        client: Any,
        context: Any,
        selection_scope: Any,
    ) -> Any:
        """Read the engagement lanes the per-source context asked for.

        Returns ``None`` when no requested lane is supported by the provider, so
        a platform without likes/reposts keeps the context's unsupported warning
        instead of an empty candidate batch.
        """
        from app.services.collection.candidates import CandidateBudget, expand_candidates

        engagements = tuple(getattr(context, "engagement_types", ()) or ())
        capabilities = getattr(context, "capabilities", None)
        build_adapter = getattr(context, "adapter", None)
        if not engagements or capabilities is None or not callable(build_adapter):
            return None
        adapter = build_adapter(client)
        if adapter is None:
            return None
        lanes = []
        for engagement in engagements:
            if not capabilities.supports(engagement):
                continue
            fetch = getattr(adapter, f"fetch_{engagement}", None)
            if callable(fetch):
                lanes.append((engagement, fetch))
        if not lanes:
            return None
        return await expand_candidates(
            content,
            lanes,
            budget=CandidateBudget(context.intent.candidates.limit),
            scope=selection_scope,
            collect_per_post=True,
            per_post_limit=100,
        )

    def _profile_fetch(self, context: Any, client: Any) -> Any:
        """The provider's profile fetch for a city-enabled context, if it has one.

        `None` means the platform cannot enrich profiles at all (its capability
        says so and the context already carries the warning), not that it failed.
        """
        capabilities = getattr(context, "capabilities", None)
        build_adapter = getattr(context, "adapter", None)
        if capabilities is None or not getattr(capabilities, "profiles", False) or not callable(build_adapter):
            return None
        adapter = build_adapter(client)
        fetch = getattr(adapter, "fetch_profiles", None)
        return fetch if callable(fetch) else None

    async def _store_candidates(self, items: list, source: Source, task_id: int | None, context: Any) -> int:
        """Persist discovered identities outside the collected-content path.

        A candidate is never a `collected_items` row: it is an identity awaiting
        an operator. `status` starts as `new`, or `confirmed` when the task
        allows automatic confirmation; the task-wide cap was already applied by
        the expansion. The caller owns the failure policy.
        """
        from app.core.database import new_session
        from app.models import CollectionCandidate
        from app.services.collection.intent import CONFIRM_AUTO

        limit = getattr(context.intent, "candidates", None)
        status = "confirmed" if getattr(limit, "confirm", None) == CONFIRM_AUTO else "new"
        rows = []
        for item in items:
            evidence = dict(item.get("evidence") or {})
            evidence["task_id"] = task_id
            rows.append(
                {
                    **item,
                    "evidence": evidence,
                    "status": status,
                    "source_id": getattr(source, "id", None),
                    "discovered_by": "collection",
                }
            )
        session = new_session()
        try:
            async with session.begin():
                stored = await CollectionCandidate.objects.store_candidates(session, rows)
        finally:
            await session.close()
        logger.info(f"Stored {stored} collection candidate(s) for source {source.id}")
        return stored

    async def collect_from_source(
        self,
        source: Source,
        content_type: str = "posts",
        analyze: bool = True,
        force_reanalyze: bool = False,
        run_id: Optional[int] = None,
        dry_run: bool = False,
        selection_scope: Any = None,
        task_id: int | None = None,
        collection_context: Any = None,
        seen_items: set[tuple[str, str, str]] | None = None,
        report_empty: bool = False,
        derived_feed: bool = False,
        max_reader=None,
    ) -> Optional[dict]:
        """
        Collect content from a single source.

        Args:
                source: Source to collect from
                content_type: Type of content to collect (posts, comments, etc.)
                analyze: Whether to run AI analysis on collected content
                force_reanalyze: Bypass dedup and re-analyze everything (full-cycle refresh)
                run_id: The job this batch belongs to
                collection_context: Parsed task intent and provider capabilities for
                        this source; metadata only until the comments/engagement lanes land.
                dry_run: Read-only rehearsal: fetch and report, but write no raw rows,
                        call no model and do not advance `last_checked`

        Returns:
                Dict with collection results or None if failed
        """
        try:
            from app.models import Platform

            if isinstance(source.source_type, str):
                source.source_type = SourceType.get_by_value(source.source_type)
                if not source.source_type:
                    logger.error(f"Invalid source type: {source.source_type}")
                    return None

            if (
                source.source_type == SourceType.SEARCH
                and str(source.external_id).startswith("discovery:")
                and not derived_feed
            ):
                # A task search target is not itself a provider query.
                return None
            platform_id = source.platform_id
            try:
                platform_obj = source.platform
            except Exception:
                platform_obj = None

            if not platform_obj or (max_reader is None and not hasattr(platform_obj, "params")):
                platform_obj = await Platform.objects.get(id=platform_id)

            # Telegram personal pull never reaches the legacy vault client. The
            # new route is default-OFF and fails explicitly rather than falling
            # back; Bot API push remains on its independent admission contract.
            from app.services.social.telegram_modes import is_bot_push
            from app.types import PlatformType

            if platform_obj.platform_type == PlatformType.TELEGRAM and not is_bot_push(source.params):
                from app.services.monitoring.telegram_collection import collect_personal_telegram

                return await collect_personal_telegram(
                    self,
                    source,
                    content_type=content_type,
                    analyze=analyze,
                    force_reanalyze=force_reanalyze,
                    run_id=run_id,
                    dry_run=dry_run,
                    selection_scope=selection_scope,
                    task_id=task_id,
                    collection_context=collection_context,
                    seen_items=seen_items,
                    report_empty=report_empty,
                    derived_feed=derived_feed,
                )

            if platform_obj.platform_type == PlatformType.MAX:
                if max_reader is None:
                    return None
                client = max_reader
            else:
                client = get_social_client(platform_obj)
            from app.services.monitoring.selection_store import limit_reached as selection_limit_reached
            from app.services.monitoring.selection_store import source_limit

            task_limit = getattr(getattr(collection_context, "intent", None), "limit", None)
            effective_limit = source_limit(source, task_limit)

            # Collect data with date parameters preserved
            logger.info(
                f"Collecting {content_type} from source {source.id} ({source.name}) ... [{source.last_checked}]"
            )

            # Provider clients read the source's existing params. Overlay the task
            # cap only for this call, then restore the exact original params object;
            # source-level settings may narrow the task cap via source_limit().
            original_params = source.params
            if collection_context is not None:
                params = dict(original_params or {})
                collection_params = params.get("collection")
                params["collection"] = dict(collection_params) if isinstance(collection_params, dict) else {}
                params["collection"]["limit"] = effective_limit
                source.params = params
            try:
                provider_content = await client.collect_data(source, content_type)
            finally:
                if collection_context is not None:
                    source.params = original_params

            from app.services.task_search_batches import current_batch

            batch = current_batch.get()
            if batch and provider_content is not None:
                provider_content = batch.parents(provider_content)
            parent_count = min(len(provider_content or []), effective_limit)
            scheduled = bool(getattr(source, "search_bounds", None))
            if scheduled:
                if (not batch and getattr(source, "search_full", False)) or len(
                    provider_content or []
                ) > effective_limit:
                    return {"limit_reached": True}
                if provider_content is None:
                    return None
                parent_limit_reached = False
            else:
                parent_limit_reached = selection_limit_reached(provider_content or [], effective_limit)
            content = list(provider_content or [])[:effective_limit]

            if not content:
                logger.warning(f"No content collected from source {source.id}")
                if report_empty:
                    return {
                        "source_id": source.id,
                        "content_count": 0,
                        "parent_count": parent_count,
                        "new_items": 0,
                        "staged": 0,
                        "content_hashes": [],
                        "selected_hashes": [],
                        "limit_count": effective_limit,
                        "limit_reached": parent_limit_reached,
                        "empty": True,
                        "public_coverage_limited": getattr(client, "public_coverage_limited", False) is True,
                    }
                return None

            logger.info(f"Collected {len(content)} items from source {source.id}")

            # A comment-enabled task reads each eligible post's comments before
            # selection, because the thread decides together: a matching comment
            # keeps a post whose own text does not match. The expansion is capped
            # per post and in total and reports every cap it hit.
            comments = None
            if collection_context is not None and getattr(collection_context, "includes_comments", False):
                try:
                    comments = await self._expand_comments(content, client, collection_context, selection_scope)
                except Exception:  # noqa: BLE001 — comments never fail the post batch
                    logger.warning("collection_comments_failed error_code=comments_operation_failed")
                    comments = None
                if scheduled and comments is not None and comments.limit_reached:
                    if not batch:
                        return {"limit_reached": True}
                    if batch.replies:
                        batch.reason = "unknown"
                if comments is not None and comments.items:
                    _attach_parent_context(content, comments.items)
                    content = list(content) + list(comments.items)
                    logger.info(
                        f"Collected {len(comments.items)} comments for {comments.posts} post(s) "
                        f"from source {source.id}"
                    )

            # Engagement lanes answer "who reacted": they produce candidates, never
            # text rows, and share one task-wide cap. A candidate is stored outside
            # the collected-content path, so likes never inflate `content_count`.
            candidates = None
            if collection_context is not None and getattr(collection_context, "engagement_types", ()):
                try:
                    candidates = await self._expand_candidates(content, client, collection_context, selection_scope)
                except Exception:  # noqa: BLE001 — candidates never fail the post batch
                    logger.warning("collection_candidates_failed error_code=candidates_operation_failed")
                    candidates = None
            if scheduled and candidates is not None and candidates.limit_reached:
                return {"limit_reached": True}
            if candidates is not None and getattr(candidates, "by_post", None):
                for item in content:
                    if not isinstance(item, dict) or str(item.get("content_type") or "post").lower() == "comment":
                        continue
                    ext_id = str(item.get("external_id") or "")
                    actors = candidates.by_post.get(ext_id) if ext_id else None
                    if not actors:
                        continue
                    bounded = [
                        {
                            "name": str(actor.get("name") or "")[:120],
                            "url": actor.get("url"),
                            "label": "Репост" if actor.get("label") == "Репост" else "Нравится",
                        }
                        for actor in actors[:100]
                        if actor.get("name")
                    ]
                    if bounded:
                        metrics = item.get("metrics") if isinstance(item.get("metrics"), dict) else {}
                        item["metrics"] = {**metrics, "reaction_people": bounded}

            # A city is not a post attribute: it is declared by the author's or
            # community's profile, so it arrives through the enrichment lane and
            # carries its source. Without the capability the gate is skipped with an
            # explicit reason instead of sending a whole batch to review.
            city_scope = _city_scope(collection_context)
            profile_fetch = self._profile_fetch(collection_context, client) if city_scope is not None else None
            profiles = None
            if city_scope is not None and profile_fetch is not None:
                try:
                    from app.services.collection.profiles import enrich_posts

                    profiles = await enrich_posts(content, profile_fetch)
                except Exception:  # noqa: BLE001 — enrichment never fails the post batch
                    logger.warning("collection_profiles_failed error_code=profiles_operation_failed")
                    profiles = None
                if candidates is not None and candidates.items:
                    try:
                        from app.services.collection.profiles import enrich_candidates

                        await enrich_candidates(candidates.items, profile_fetch)
                    except Exception:  # noqa: BLE001 — a candidate keeps an unknown city
                        logger.warning("collection_candidate_profiles_failed error_code=profiles_operation_failed")

            candidates_stored = 0
            if candidates is not None and candidates.items and not dry_run:
                try:
                    candidates_stored = await self._store_candidates(
                        candidates.items, source, task_id, collection_context
                    )
                except Exception:  # noqa: BLE001 — storage failure is reported, not raised
                    logger.warning("collection_candidates_storage_failed error_code=storage_operation_failed")
            candidates_report = None
            if candidates is not None and collection_context is not None:
                confirm_mode = getattr(getattr(collection_context.intent, "candidates", None), "confirm", None)
                candidates_report = candidates.summary(
                    stored=0 if dry_run else candidates_stored,
                    confirm=confirm_mode,
                    dry_run=dry_run,
                )
            profiles_report = _profiles_report(city_scope, profiles, profile_fetch is not None)

            # The item hashes, whatever happens next.
            #
            # These are the run's own record of what the platform handed us, and
            # they go into `jobs.result` unconditionally. The analyser keeps its
            # own copy in `ai_analytics.summary_data["content_hashes"]` — but
            # only if it got as far as saving, so relying on it alone is exactly
            # how a broken analysis turns every re-collection into "32 new" for
            # good. Written here, the ledger survives a failed analysis.
            from app.services.ai.dedup import item_hash
            from app.services.monitoring.selection import SelectionScope, select_for_collection
            from app.services.monitoring.selection_store import record_collection_selection

            hashes = [item_hash(item) for item in content]

            # Selection is a collection decision now. Apply it to the fetched
            # batch before staging; only selected/needs-review rows are stored.
            # Thread mode groups a post with its comments so a matching comment
            # can keep a non-matching parent.
            selection_result = select_for_collection(
                content,
                selection_scope if selection_scope is not None else SelectionScope(),
                thread=any(str(item.get("content_type") or "").lower() == "comment" for item in content),
                # The gate exists only when the provider could actually answer it.
                city=city_scope if profiles is not None else None,
            )
            selected_hashes = [item_hash(item) for item in selection_result.selected if isinstance(item, dict)]
            selection_by_hash = {
                item_hash(decision.item): (decision.status, decision.reason)
                for decision in selection_result.decisions
                if isinstance(decision.item, dict)
            }
            analysis_content = list(selection_result.selected)
            stage_content = content if selection_result.selected or selection_result.needs_review else []
            new_item_content = content
            claimed_identities: set[tuple[str, str, str]] = set()
            duplicate_count = 0
            run_dedup_enabled = seen_items is not None
            if run_dedup_enabled and seen_items is not None:
                from app.services.collection.planner import item_identity

                selected_object_ids = {id(item) for item in selection_result.selected}
                eligible_object_ids = selected_object_ids | {id(item) for item in selection_result.needs_review}
                stage_content = []
                analysis_content = []
                new_item_content = []
                counted_identities: set[tuple[str, str, str]] = set()
                for item in content:
                    identity = item_identity(item) if isinstance(item, dict) else None
                    if identity is None:
                        new_item_content.append(item)
                    elif identity not in seen_items and identity not in counted_identities:
                        new_item_content.append(item)
                        counted_identities.add(identity)

                    if id(item) not in eligible_object_ids:
                        continue
                    if identity is not None and (identity in seen_items or identity in claimed_identities):
                        duplicate_count += 1
                        continue
                    stage_content.append(item)
                    if id(item) in selected_object_ids:
                        analysis_content.append(item)
                    if identity is not None:
                        claimed_identities.add(identity)

            if batch:
                if len(stage_content) > batch.left("saved"):
                    batch.reason = "unknown"
                    stage_content = stage_content[: batch.left("saved")]
                selected_hashes = [item_hash(item) for item in stage_content if item in analysis_content]
                claimed_identities = {item_identity(item) for item in stage_content if item_identity(item)}
            # Count through the existing source-scoped dedup index, excluding
            # identities an earlier lane in this run already claimed.
            new_count = await self._count_new_items(new_item_content, source)
            # A dry run answers "what would this source give us?" without
            # touching the write-ahead copy, spending a model call, or moving the
            # collection cursor: a rehearsal that advanced `last_checked` would
            # make the following real run skip exactly the window it rehearsed.
            if dry_run:
                if run_dedup_enabled and seen_items is not None:
                    seen_items.update(claimed_identities)
                # A rehearsal must answer the operator's real question: not just
                # "how many rows came back" but "how many of them would this
                # task actually analyse". Selection runs over the full fetched
                # batch; only its counters and a small sample are returned.
                selection_preview = {
                    "eligible": len(selection_result.selected),
                    "needs_review": len(selection_result.needs_review),
                    "rejected": len(selection_result.rejected),
                    "reasons": dict(selection_result.reasons),
                    "unknown_tracked_users": list(selection_result.unknown_tracked_users),
                    "city": _city_preview(selection_result, city_scope),
                    "sample": _dry_run_preview(selection_result.selected, limit=3, text_limit=240),
                }
                return {
                    "source_id": source.id,
                    "content_count": len(content),
                    "parent_count": parent_count,
                    "limit_count": effective_limit,
                    "limit_reached": parent_limit_reached,
                    "duplicate_count": duplicate_count,
                    "new_items": new_count,
                    "analyzed": False,
                    "analytics_count": 0,
                    "staged": 0,
                    "content_hashes": hashes,
                    "selected_hashes": selected_hashes,
                    "dry_run": True,
                    "preview": _dry_run_preview(content),
                    "selection": selection_preview,
                    "comments": comments.summary() if comments is not None else None,
                    "candidates": candidates_report,
                    "profiles": profiles_report,
                    "collection": _collection_summary(collection_context),
                }

            # Write the raw batch first, then analyse it.
            #
            # Order matters and it is the whole point: the staged rows are a
            # write-ahead copy. While the LLM call runs (or fails, or the worker is
            # killed) the content is on disk, so a later `analyze` run can pick it
            # up. Rows are retired per the analyses that actually saved something,
            # which is why a failed analysis leaves the batch staged for a retry.
            staged = 0
            if stage_content:
                stage_options = (
                    {"raise_on_error": True}
                    if scheduled or run_dedup_enabled or derived_feed or max_reader is not None
                    else {}
                )
                staged = await self._stage_items(
                    stage_content,
                    source,
                    run_id,
                    durable=all(item.get("platform") == "telegram" for item in stage_content),
                    selection=selection_by_hash,
                    **stage_options,
                )
                if run_dedup_enabled and seen_items is not None:
                    seen_items.update(claimed_identities)

            # Rejected text is not stored, but its identity/count/reason is:
            # `collection_seen` keeps dedupe stable and the lane run explains
            # why the batch was narrowed. Best-effort; raw staging is already safe.
            await record_collection_selection(
                source,
                content,
                selection_result,
                run_id=run_id,
                task_id=task_id,
                limit_count=effective_limit,
                limit_reached=parent_limit_reached,
            )

            analytics = None
            analysis_errors = None
            if analyze and analysis_content:
                # Inline analysis sees only collection-selected items; the later
                # analyze path reads the same statuses and does not re-filter.
                # This collector reuses its analyzer across sources/users. Report only
                # this call's measured delta, never old failures or coerced counters.
                errors_before = getattr(self.analyzer, "reported_errors", None)
                analytics = await self.analyzer.analyze_content(
                    analysis_content, source, force_reanalyze=force_reanalyze
                )
                errors_after = getattr(self.analyzer, "reported_errors", None)
                if (
                    type(errors_before) is int
                    and errors_before >= 0
                    and type(errors_after) is int
                    and errors_after >= errors_before
                ):
                    analysis_errors = errors_after - errors_before
                await self._retire_staged(source, analytics)
            # No analysis this run: the staged rows are the deliverable, left for
            # the separate `analyze` step to drain.

            if not derived_feed and not scheduled:
                await Source.objects.update_last_checked(source.id)  # type: ignore[attr-defined]

            result = {
                "source_id": source.id,
                "public_coverage_limited": getattr(client, "public_coverage_limited", False) is True,
                "content_count": len(content),
                "parent_count": parent_count,
                "limit_count": effective_limit,
                "limit_reached": parent_limit_reached,
                "duplicate_count": duplicate_count,
                "new_items": new_count,
                "analyzed": analyze,
                "analytics_count": len(analytics) if analytics else 0,
                # Rows written to `collected_items` this run. Still there if the
                # analysis failed or is deferred — that is the honest count of the
                # raw copy, not of what survived it.
                "staged": staged,
                "selected": len(selection_result.selected),
                "needs_review": len(selection_result.needs_review),
                "rejected": len(selection_result.rejected),
                "selection": {
                    "eligible": len(selection_result.selected),
                    "needs_review": len(selection_result.needs_review),
                    "rejected": len(selection_result.rejected),
                    "reasons": dict(selection_result.reasons),
                    "unknown_tracked_users": list(selection_result.unknown_tracked_users),
                    "city": _city_preview(selection_result, city_scope),
                },
                # This run's "seen" ledger, carried in the job result.
                "content_hashes": hashes,
                "selected_hashes": selected_hashes,
                # Comment expansion evidence: parents read, comments fetched and
                # every cap the lane hit. `None` means the task did not ask for
                # comments or the platform cannot provide them.
                "comments": comments.summary() if comments is not None else None,
                # Engagement evidence: identities discovered per lane and how many
                # were actually stored. Candidates are never staged as text.
                "candidates": candidates_report,
                # Profile evidence: identities enriched, cities unknown, and the
                # reason the city gate could not run at all.
                "profiles": profiles_report,
                "collection": _collection_summary(collection_context),
            }
            # A run that only had the deployment credential says which platform
            # needed the personal one and what the person can do about it. It is
            # not an error: the numbers above are real, just narrower.
            narrowed = getattr(client, "narrowed_by", None)
            if narrowed is not None:
                result["narrowed_access"] = {
                    "platform": narrowed.platform,
                    "hint": narrowed.hint,
                }
            if analysis_errors is not None:
                result["analysis_errors"] = analysis_errors
            if NOTIFICATIONS_AVAILABLE and not derived_feed and not getattr(source, "search_bounds", None):
                try:
                    from app.services.notifications.lifecycle import source_recovered

                    await source_recovered(source)
                except Exception:
                    logger.warning("collection_notification_recovery_failed")
            return result

        except SourceRateLimited:
            # Deferred, not failed: no error notification or operator alert. The
            # caller records the source as rate limited for the next run.
            logger.warning("collection_source_deferred error_code=rate_limited")
            raise
        except Exception as e:
            logger.error("collection_source_failed error_code=collection_operation_failed")

            # Send critical notification if available
            if NOTIFICATIONS_AVAILABLE and not derived_feed and not getattr(source, "search_bounds", None):
                try:
                    # Operator collection may be unscoped; the source owns this notification.
                    notification_tenant = getattr(source, "tenant_id", None)
                    if notification_tenant is not None and (is_bypass() or current_tenant_id() == notification_tenant):
                        with tenant_scope(notification_tenant):
                            await notify.create(
                                title=f"Ошибка сбора источника {source.name}",
                                message="Не удалось собрать данные. Проверьте подключение и права доступа к источнику.",
                                ntype=NotificationType.API_ERROR,
                                entity_type="source",
                                entity_id=source.id,
                                send_to_messenger=False,
                            )
                    else:
                        logger.warning("Collection notification skipped: source workspace unavailable or unauthorized")
                except Exception:
                    logger.warning("Collection workspace notification failed")
                try:
                    await messenger_service.send_operator_alert("collection_failed")
                except Exception:
                    logger.warning("Collection operator alert failed")

            # Re-raise so the caller can tell a real failure (error) apart from a
            # legitimately empty result (no content). Swallowing here turns every
            # API/network failure into "no content".
            raise

    async def collect_from_platform(
        self,
        platform_id: int,
        source_types: Optional[list[SourceType]] = None,
        analyze: bool = True,
    ) -> dict:
        """
        Collect content from all active sources on a platform.

        Args:
                platform_id: Platform ID
                source_types: Optional list of source types to filter by
                analyze: Whether to run AI analysis

        Returns:
                Dict with collection statistics
        """
        # Build query
        query = Source.objects.filter(platform_id=platform_id, is_active=True)

        if source_types:
            # Filter by source types using __in lookup
            query = query.filter(source_type__in=[st.name for st in source_types])

        sources = await query

        source_types_info = "all types"
        if source_types:
            source_types_info = ", ".join([st.name for st in source_types])

        logger.info(f"Collecting sources on platform {platform_id} for [{source_types_info}]")

        results = {
            "total_sources": len(sources),
            "successful": 0,
            "failed": 0,
            "total_items": 0,
            "total_new_items": 0,
            "source_types": source_types_info,
        }

        for source in sources:
            result = await self.collect_from_source(
                source,
                analyze=analyze,
            )
            if result:
                results["successful"] += 1
                results["total_items"] += result["content_count"]
                results["total_new_items"] += result.get("new_items", result["content_count"])
            else:
                results["failed"] += 1

        logger.info(f"Collection complete: {results}")
        return results

    async def _analyze_content(
        self,
        content: list[dict],
        source: Source,
        topic_chain_id: Optional[str] = None,
        parent_analysis_id: Optional[int] = None,
    ):
        """
        Run AI analysis on collected content in a single comprehensive pass.

        Args:
                content: List of normalized content items
                source: Source from which content was collected
                topic_chain_id: Optional chain ID for ongoing topics
                parent_analysis_id: Optional parent analysis ID for threaded analysis
        """
        try:
            await self.analyzer.base_analyze_content(
                content, source, topic_chain_id=topic_chain_id, parent_analysis_id=parent_analysis_id
            )
        except Exception as e:
            logger.error("collection_analysis_failed error_code=analysis_operation_failed")
