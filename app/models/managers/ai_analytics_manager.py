from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Optional, Sequence

from sqlalchemy import select

from app.core.database import with_db_session

from ...types import PeriodType
from .base_manager import BaseManager


class AIAnalyticsManager(BaseManager):
    """Manager for AI analytics operations.

    No method takes a session: reads go through the queryset, so the tenant
    guard in `BaseManager` applies and a caller cannot accidentally read another
    workspace's analytics. The previous signatures took a caller-owned
    `AsyncSession` and ran hand-built `select()` statements on it, which
    bypassed that guard entirely.
    """

    def __init__(self):
        # Use string literal to avoid circular import
        from ..analysis.ai_analytics import AIAnalytics

        super().__init__(AIAnalytics)

    @with_db_session
    async def create(self, session, *, _producer_job_id=None, **kwargs):
        if "producer_job_id" in kwargs:
            raise ValueError("Analysis producer is server-managed")
        producer = _producer_job_id if type(_producer_job_id) is int and _producer_job_id > 0 else None
        return await super().create(session=session, producer_job_id=producer, **kwargs)

    @with_db_session
    async def update_by_id(self, instance_id, session, *, _producer_job_id=None, **kwargs):
        if "producer_job_id" in kwargs:
            raise ValueError("Analysis producer is server-managed")
        row = await self.get(id=instance_id, session=session)
        if row is None:
            return None
        await session.refresh(row, with_for_update=True)
        # Never assign ownership to a reused row; an unknown/different writer
        # permanently clears the original exclusive attribution.
        producer = row.producer_job_id
        if type(_producer_job_id) is not int or producer != _producer_job_id:
            producer = None
        return await super().update_by_id(instance_id, session=session, producer_job_id=producer, **kwargs)

    async def most_similar_by_topics(
        self, source_id: int, topics: list[str], *, threshold: float = 0.3
    ) -> Optional[Any]:
        """Closest prior analysis for this source by main_topics Jaccard similarity.

        Raw SQL is unavoidable here: `main_topics` is a json column and
        PostgreSQL defines no ranked similarity for it. The topic array is
        expanded per row (`json_array_elements_text` with a json_typeof array
        guard — older rows may hold scalars), the ratio compares unnest
        INTERSECT/UNION with the candidate list, and only the overlap operator
        `&&` filters, since no intersection/union operators exist for arrays.
        Parameters bind through explicit CAST(... AS text[]): a `:name::text[]`
        form breaks SQLAlchemy text() parsing. Schema is interpolated (raw SQL
        bypasses the metadata layer); the matched id is loaded back through the
        ordinary queryset so the tenant guard applies to the returned record.
        """
        from sqlalchemy import text

        from ...core.config import settings

        if type(topics) is not list or not topics:
            return None
        statement = text(
            f"""
            WITH topics AS (
                SELECT b.id,
                       COALESCE((SELECT array_agg(x) FROM json_array_elements_text(
                           CASE WHEN json_typeof(b.main_topics) = 'array' THEN b.main_topics ELSE '[]'::json END
                       ) AS x), ARRAY[]::text[]) AS topics_arr
                FROM {settings.DB_SCHEMA}.ai_analytics b
                WHERE b.source_id = :source_id AND b.main_topics IS NOT NULL
            ),
            ranked_analytics AS (
                SELECT id,
                       (SELECT count(*) FROM (SELECT unnest(topics_arr) INTERSECT SELECT unnest(CAST(:topics AS text[]))) s)::float /
                       GREATEST((SELECT count(*) FROM (SELECT unnest(topics_arr) UNION SELECT unnest(CAST(:topics AS text[]))) s), 1) as similarity
                FROM topics
                WHERE topics_arr && CAST(:topics AS text[])
            )
            SELECT id, similarity FROM ranked_analytics
            WHERE similarity >= :threshold
            ORDER BY similarity DESC
            LIMIT 1
        """
        )
        async with self._get_owned_session() as session:
            row = (
                await session.execute(
                    statement,
                    {"source_id": source_id, "topics": topics, "threshold": threshold},
                )
            ).first()
        if row is None:
            return None
        return await self.filter(id=int(row[0])).first()

    async def delete_expired(self, cutoff: datetime) -> int:
        """Retention sweep: delete rows whose last write is before `cutoff`.

        Runs through the scoped queryset, so it touches only the current tenant
        (or the explicit platform bypass). A row referenced by a bot action is
        kept as evidence for that action. Attempt-journal rows are separate and
        reference analyses by plain integers, so accounting is not deleted here.
        """
        from sqlalchemy import select

        from app.models import AIAnalytics, BotAction

        if cutoff.tzinfo is None:
            raise ValueError("Retention cutoff must be timezone-aware")
        # Correlated to the deleted row; never an uncorrelated "any action exists".
        referenced = (
            select(BotAction.id).where(BotAction.analytics_id == AIAnalytics.id).correlate(AIAnalytics).exists()
        )
        return await self.filter(AIAnalytics.updated_at < cutoff, ~referenced).delete()

    async def get_by_source_id(self, source_id: int, skip: int = 0, limit: int = 100) -> Sequence[Any]:
        """Retrieve analytics by source ID with pagination."""
        return await (
            self.filter(source_id=source_id).order_by(self.model.analysis_date.desc()).offset(skip).limit(limit)
        )

    async def get_latest_by_source_id(self, source_id: int) -> Optional[Any]:
        """Get latest analytics for a source."""
        return await self.filter(source_id=source_id).order_by(self.model.analysis_date.desc()).first()

    async def get_by_date_range(
        self,
        source_id: int,
        start_date: date,
        end_date: date,
        period_type: PeriodType = PeriodType.DAY,
    ) -> Sequence[Any]:
        """
        Retrieve analytics for a source within date range.

        Args:
                source_id: ID of the source
                start_date: Start date of the period
                end_date: End date of the period
                period_type: Type of period ('day', 'week')

        Returns:
                List of AIAnalytics objects
        """
        return await self.filter(
            source_id=source_id,
            analysis_date__gte=start_date,
            analysis_date__lte=end_date,
            period_type=period_type,
        ).order_by(self.model.analysis_date)

    async def get_daily_summary(self, analysis_date: date) -> Sequence[Any]:
        """Get all daily summaries for a specific date."""
        return await self.filter(analysis_date=analysis_date, period_type=PeriodType.DAY).order_by(self.model.source_id)

    async def save_analysis(
        self,
        source_id: int,
        analysis_date: date,
        summary_data: dict,
        period_type: PeriodType = PeriodType.DAY,
        topic_chain_id: Optional[str] = None,
        parent_analysis_id: Optional[int] = None,
        llm_model: Optional[str] = None,
        prompt_text: Optional[str] = None,
        response_payload: Optional[dict] = None,
        analysis_fingerprint: str = "legacy",
    ) -> Any:
        """
        Save AI analysis results with full LLM tracing.

        Upserts on (source, date, period, context): an existing row is updated in place,
        otherwise a new one is created. `create()` stamps `tenant_id` from the
        ambient scope, so callers must run inside `tenant_scope(...)`.

        Returns:
                The created or updated AIAnalytics object
        """
        existing = await self.get(
            source_id=source_id,
            analysis_date=analysis_date,
            period_type=period_type,
            analysis_fingerprint=analysis_fingerprint,
        )

        updates: dict[str, Any] = {"summary_data": summary_data}
        if topic_chain_id:
            updates["topic_chain_id"] = topic_chain_id
        if parent_analysis_id:
            updates["parent_analysis_id"] = parent_analysis_id
        if llm_model:
            updates["llm_model"] = llm_model
        if prompt_text:
            updates["prompt_text"] = prompt_text
        if response_payload:
            updates["response_payload"] = response_payload

        if existing:
            return await self.update_by_id(existing.id, **updates)

        return await self.create(
            source_id=source_id,
            analysis_date=analysis_date,
            period_type=period_type,
            analysis_fingerprint=analysis_fingerprint,
            **updates,
        )

    async def get_trends(self, source_id: int, days: int = 30) -> dict:
        """
        Get trends analysis for a source over time.

        Args:
                source_id: ID of the source
                days: Amount days to analyze

        Returns:
                Dictionary with trend analysis
        """
        end_date: date = date.today()
        start_date: date = end_date - timedelta(days=days)

        analytics = await self.get_by_date_range(source_id, start_date, end_date)

        if not analytics:
            return {}

        # Extract trend data from summary_data
        trends = {
            "mood_trend": [],
            "activity_trend": [],
            "topics_evolution": [],
            "period": {"start": start_date, "end": end_date},
        }

        for analysis in analytics:
            summary = analysis.summary_data

            # Mood trend
            if "mood_analysis" in summary:
                mood_data = summary["mood_analysis"]
                trends["mood_trend"].append(
                    {
                        "date": analysis.analysis_date,
                        "positive": mood_data.get("positive", 0),
                        "negative": mood_data.get("negative", 0),
                        "neutral": mood_data.get("neutral", 0),
                    }
                )

            # Activity trend — read the real per-day stats written by the
            # analyzer under content_statistics (active_users, messages_count,
            # engagement_rate). The legacy "activity_metrics" key is kept as a
            # fallback for rows stored before those fields existed.
            activity = summary.get("content_statistics") or summary.get("activity_metrics") or {}
            if activity:
                trends["activity_trend"].append(
                    {
                        "date": analysis.analysis_date,
                        "messages_count": activity.get("messages_count", 0),
                        "active_users": activity.get("active_users", 0),
                        "engagement_rate": activity.get("engagement_rate", 0),
                    }
                )

            # Topics evolution
            if "top_topics" in summary:
                topics_data = summary["top_topics"]
                trends["topics_evolution"].append({"date": analysis.analysis_date, "topics": topics_data})

        return trends

    async def get_by_topic_chain(self, topic_chain_id: str) -> Sequence[Any]:
        """
        Get all analytics in a topic chain.

        Args:
                topic_chain_id: Chain ID to filter by

        Returns:
                List of AIAnalytics objects in the chain
        """
        return await self.filter(topic_chain_id=topic_chain_id).order_by(self.model.analysis_date)

    async def get_children(self, parent_id: int) -> Sequence[Any]:
        """
        Get child analytics for a parent analysis.

        Args:
                parent_id: Parent analysis ID

        Returns:
                List of child AIAnalytics objects
        """
        return await self.filter(parent_analysis_id=parent_id).order_by(self.model.analysis_date)

    async def get_sources_without_recent_analysis(self, days: int = 1) -> Sequence[int]:
        """
        Get source IDs that haven't been analyzed in the specified days.

        Reads through `Source.objects`, so the result is limited to the ambient
        workspace — the old version executed a bare `select(Source.id)` on the
        caller's session and would have returned every workspace's sources.

        Args:
                days: Amount days to check back

        Returns:
                List of source IDs that need analysis
        """
        from ..collection.source import Source

        cutoff_date: date = date.today() - timedelta(days=days)

        # Subquery over the analytics of the last `days` days
        recent = select(self.model.source_id).where(self.model.analysis_date >= cutoff_date)

        # Active sources that have no recent analysis
        rows = await Source.objects.filter(is_active=True).exclude(Source.id.in_(recent)).values(Source.id).rows()
        return [row[0] for row in rows]

    async def get_chains_summary(
        self,
        source_id: int | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """
        List all topic chains with aggregated stats.

        Each chain shows its label, number of analyses, date range, and top
        topics. Ready for the ``analytics_chains`` agent tool (Phase 5).

        Args:
                source_id: Filter to one source (optional)
                start_date: Include analyses from this date (optional)
                end_date: Include analyses up to this date (optional)
                limit: Maximum number of chains to return (default 50)

        Returns:
                List of chain summaries sorted by latest analysis date
        """
        q = self.filter()
        if source_id is not None:
            q = q.filter(source_id=source_id)
        if start_date:
            q = q.filter(analysis_date__gte=start_date)
        if end_date:
            q = q.filter(analysis_date__lte=end_date)

        rows = await q.order_by(self.model.topic_chain_id, self.model.analysis_date.desc())

        from app.services.ai.chain_resolver import human_chain_label

        by_chain: dict[str, dict[str, Any]] = {}
        for row in rows:
            cid = row.topic_chain_id
            if not cid:
                continue
            if cid not in by_chain:
                by_chain[cid] = {
                    "topic_chain_id": cid,
                    "chain_label": row.chain_label or human_chain_label(row.summary_data) or cid,
                    "total_analyses": 0,
                    "first_date": row.analysis_date.isoformat() if row.analysis_date else None,
                    "last_date": None,
                    "sources": set(),
                    "main_topics": [],
                }
            entry = by_chain[cid]
            entry["total_analyses"] += 1
            if row.analysis_date:
                entry["last_date"] = row.analysis_date.isoformat()
            if row.source_id:
                entry["sources"].add(row.source_id)
            if row.main_topics:
                for t in row.main_topics:
                    if t not in entry["main_topics"]:
                        entry["main_topics"].append(t)

        result = []
        for cid, entry in by_chain.items():
            entry["sources"] = list(entry["sources"])
            entry["main_topics"] = entry["main_topics"][:5]
            result.append(entry)

        result.sort(key=lambda x: x["last_date"] or "", reverse=True)
        return result[:limit]

    async def get_chain_detail(self, topic_chain_id: str) -> dict[str, Any] | None:
        """
        Full detail for one topic chain: all analyses with metrics and evolution.

        Returns None if the chain has no rows. Used by ``analytics_chain_detail``
        (Phase 5).

        Args:
                topic_chain_id: The chain identifier

        Returns:
                Chain detail dict or None
        """
        from app.services.ai.topic_chain_service import TopicChainService

        rows = await self.get_by_topic_chain(topic_chain_id)
        if not rows:
            return None

        service = TopicChainService()
        chain_data = service.build_topic_chain(list(rows))

        stats = service.get_topic_statistics(chain_data.get(topic_chain_id, {}))

        base = chain_data.get(topic_chain_id, {})
        base["topic_statistics"] = stats
        return base

    async def build_period_rollups(
        self, period_type: PeriodType, start: date, end: date, source_ids: list[int] | None = None
    ) -> int:
        """Aggregate daily analytics per source and analysis context.

        Gives `period_type` its real meaning: a WEEKLY/MONTHLY run folds the
        period's DAILY rows for each source into a single row (upserted by
        `(source_id, start, period_type, analysis_fingerprint)`). Engagement and LLM cost are summed;
        the summary_data carries a period_rollup marker plus the rolled-up
        content statistics.

        Args:
                period_type: PeriodType.WEEK or PeriodType.MONTH
                start: First day of the period (also the rollup row's analysis_date)
                end: Last day of the period (inclusive)
                source_ids: the calling digest's source selection (AUD-07);
                    None keeps the legacy whole-workspace write. A selected
                    digest must not write rollups for sources it did not read.

        Returns:
                Number of rollup rows written (created or updated)
        """
        if period_type not in (PeriodType.WEEK, PeriodType.MONTH):
            return 0

        filters: dict[str, Any] = {
            "analysis_date__gte": start,
            "analysis_date__lte": end,
            "period_type": PeriodType.DAY,
        }
        if source_ids:
            filters["source_id__in"] = list(source_ids)
        daily = await self.filter(**filters)

        by_source_context: dict[tuple[int, str], list[Any]] = {}
        for row in daily:
            fingerprint = getattr(row, "analysis_fingerprint", "legacy") or "legacy"
            by_source_context.setdefault((row.source_id, fingerprint), []).append(row)

        written = 0
        for (source_id, analysis_fingerprint), rows in by_source_context.items():
            total_posts = sum((r.summary_data or {}).get("content_statistics", {}).get("total_posts", 0) for r in rows)
            messages = sum((r.summary_data or {}).get("content_statistics", {}).get("messages_count", 0) for r in rows)
            active_users = sum(
                (r.summary_data or {}).get("content_statistics", {}).get("active_users", 0) for r in rows
            )
            reactions = sum(
                (r.summary_data or {}).get("content_statistics", {}).get("total_reactions", 0) for r in rows
            )
            comments = sum((r.summary_data or {}).get("content_statistics", {}).get("total_comments", 0) for r in rows)
            views = sum((r.summary_data or {}).get("content_statistics", {}).get("total_views", 0) for r in rows)

            request_tokens = sum(r.request_tokens or 0 for r in rows)
            response_tokens = sum(r.response_tokens or 0 for r in rows)
            estimated_cost = sum(r.estimated_cost or 0 for r in rows)

            content_statistics = {
                "total_posts": total_posts,
                "messages_count": messages,
                "active_users": active_users,
                "total_reactions": reactions,
                "total_comments": comments,
                "total_views": views,
                "engagement_rate": (reactions + comments + views) / total_posts if total_posts else 0,
            }
            summary = {
                "period_rollup": {
                    "period_type": period_type.db_value,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "source_ids": [source_id],
                },
                "content_statistics": content_statistics,
            }

            existing = await self.filter(
                source_id=source_id,
                analysis_date=start,
                period_type=period_type,
                analysis_fingerprint=analysis_fingerprint,
            ).first()
            if existing:
                await self.update_by_id(
                    existing.id,
                    summary_data=summary,
                    analysis_fingerprint=analysis_fingerprint,
                    request_tokens=request_tokens or None,
                    response_tokens=response_tokens or None,
                    estimated_cost=estimated_cost or None,
                )
            else:
                await self.create(
                    source_id=source_id,
                    analysis_date=start,
                    period_type=period_type,
                    analysis_fingerprint=analysis_fingerprint,
                    summary_data=summary,
                    request_tokens=request_tokens or None,
                    response_tokens=response_tokens or None,
                    estimated_cost=estimated_cost or None,
                )
            written += 1

        return written
