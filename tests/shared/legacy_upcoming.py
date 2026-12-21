"""Former dashboard and calendar SQL contracts, outside the installed scheduler."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from app.models.managers.agent_task_manager import AgentTaskManager
from app.models.managers.task_inputs import SOURCE_BASED_JOB_TYPES

if TYPE_CHECKING:
    from app.models import AgentTask


class HistoricalScheduleQueries(AgentTaskManager):
    async def upcoming_effective(
        self, *, now: datetime, include_source_based: bool, limit: int = 3
    ) -> list["AgentTask"]:
        """Return the earliest schedules that the scheduler could actually run.

        Eligibility is evaluated in SQL before limiting, so inactive scenarios,
        paused tasks and source based tasks without an active source cannot crowd
        permitted schedules out of the home preview. Callers without source.view
        must pass ``include_source_based=False``; that path issues no source query.
        """
        from sqlalchemy import and_, exists, literal, not_, or_, select

        from app.models.analysis.agent_scenario import AgentScenario
        from app.models.collection.source import Source
        from app.models.scheduling.agent_task import AgentTask, agent_task_sources

        active_scenario = exists(
            select(literal(1)).where(
                AgentScenario.id == AgentTask.agent_scenario_id,
                AgentScenario.tenant_id == AgentTask.tenant_id,
                AgentScenario.is_active.is_(True),
            )
        )
        eligibility = [
            AgentTask.is_active.is_(True),
            AgentTask.next_run_at.is_not(None),
            or_(AgentTask.agent_scenario_id.is_(None), active_scenario),
        ]

        source_types = tuple(sorted(SOURCE_BASED_JOB_TYPES))
        if include_source_based:
            linked_source = exists(
                select(literal(1))
                .select_from(agent_task_sources.join(Source, Source.id == agent_task_sources.c.source_id))
                .where(
                    agent_task_sources.c.agent_task_id == AgentTask.id,
                    Source.tenant_id == AgentTask.tenant_id,
                    Source.is_active.is_(True),
                )
            )
            any_link = exists(select(literal(1)).where(agent_task_sources.c.agent_task_id == AgentTask.id))
            workspace_source = exists(
                select(literal(1)).where(
                    Source.tenant_id == AgentTask.tenant_id,
                    Source.is_active.is_(True),
                )
            )
            source_task_eligible = or_(linked_source, and_(not_(any_link), workspace_source))
            eligibility.append(or_(AgentTask.job_type.not_in(source_types), source_task_eligible))
        else:
            eligibility.append(AgentTask.job_type.not_in(source_types))

        return await self.filter(*eligibility).order_by(AgentTask.next_run_at.asc(), AgentTask.id.asc()).limit(limit)

    async def upcoming_effective_range(
        self,
        *,
        start: datetime,
        end: datetime,
        include_source_based: bool,
        limit: int = 100,
        after: tuple[datetime, int] | None = None,
        include_prune: bool = True,
    ) -> dict[str, Any]:
        """Return effective schedules in the half-open UTC interval ``[start, end)``.

        This is deliberately a separate read contract so existing callers of
        :meth:`upcoming_effective` keep their list return shape and limit
        semantics.  ``complete`` is false when the bounded query found more
        rows than the requested limit; callers must not present that page as a
        complete range.  Callers without ``source.view`` must pass
        ``include_source_based=False``; that path does not build source
        eligibility subqueries.
        """
        from sqlalchemy import and_, exists, literal, not_, or_, select

        from app.models.analysis.agent_scenario import AgentScenario
        from app.models.collection.source import Source
        from app.models.scheduling.agent_task import AgentTask, agent_task_sources

        if not isinstance(start, datetime) or not isinstance(end, datetime):
            raise ValueError("start and end must be datetime values")
        if start.tzinfo is None or start.utcoffset() is None or end.tzinfo is None or end.utcoffset() is None:
            raise ValueError("start and end must be timezone-aware")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")

        start_utc = start.astimezone(timezone.utc)
        end_utc = end.astimezone(timezone.utc)
        if start_utc >= end_utc:
            raise ValueError("end must be after start")

        if after is not None:
            if (
                not isinstance(after, tuple)
                or len(after) != 2
                or not isinstance(after[0], datetime)
                or after[0].tzinfo is None
                or after[0].utcoffset() is None
                or type(after[1]) is not int
                or after[1] <= 0
            ):
                raise ValueError("invalid range cursor")
            after = (after[0].astimezone(timezone.utc), after[1])
            if not start_utc <= after[0] < end_utc:
                raise ValueError("range cursor outside month")

        active_scenario = exists(
            select(literal(1)).where(
                AgentScenario.id == AgentTask.agent_scenario_id,
                AgentScenario.tenant_id == AgentTask.tenant_id,
                AgentScenario.is_active.is_(True),
            )
        )
        eligibility = [
            AgentTask.is_active.is_(True),
            AgentTask.next_run_at.is_not(None),
            or_(AgentTask.agent_scenario_id.is_(None), active_scenario),
            AgentTask.next_run_at >= start_utc,
            AgentTask.next_run_at < end_utc,
        ]

        if after is not None:
            eligibility.append(
                or_(AgentTask.next_run_at > after[0], and_(AgentTask.next_run_at == after[0], AgentTask.id > after[1]))
            )
        if not include_prune:
            eligibility.append(AgentTask.job_type != "prune")

        source_types = tuple(sorted(SOURCE_BASED_JOB_TYPES))
        if include_source_based:
            linked_source = exists(
                select(literal(1))
                .select_from(agent_task_sources.join(Source, Source.id == agent_task_sources.c.source_id))
                .where(
                    agent_task_sources.c.agent_task_id == AgentTask.id,
                    Source.tenant_id == AgentTask.tenant_id,
                    Source.is_active.is_(True),
                )
            )
            any_link = exists(select(literal(1)).where(agent_task_sources.c.agent_task_id == AgentTask.id))
            workspace_source = exists(
                select(literal(1)).where(
                    Source.tenant_id == AgentTask.tenant_id,
                    Source.is_active.is_(True),
                )
            )
            source_task_eligible = or_(linked_source, and_(not_(any_link), workspace_source))
            eligibility.append(or_(AgentTask.job_type.not_in(source_types), source_task_eligible))
        else:
            eligibility.append(AgentTask.job_type.not_in(source_types))

        rows = await (
            self.filter(*eligibility).order_by(AgentTask.next_run_at.asc(), AgentTask.id.asc()).limit(limit + 1)
        )
        complete = len(rows) <= limit
        return {"items": rows[:limit], "complete": complete}
