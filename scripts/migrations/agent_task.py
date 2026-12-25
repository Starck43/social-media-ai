"""Historical ORM access for issued work, loaded after the storage check."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Mapped, relationship

from app.core.decorators import app_label
from app.models.base import Base, TenantScopedMixin, TimestampMixin
from app.types import AgentActionType, BotTriggerType

from .schedule_schema import agent_task_sources, issued_schedules

if TYPE_CHECKING:
    from app.models.analysis.agent_scenario import AgentScenario
    from app.models.collection.source import SocialSource
    from app.models.tenancy.tenant import Tenant


@app_label("scheduling")
class AgentTask(Base, TenantScopedMixin, TimestampMixin):
    """An issued schedule. Never register a manager or accept new plans."""

    __allow_direct_write__ = False
    __table__ = issued_schedules
    __tablename__ = __table__.name

    # Reuse the table's original columns instead of creating fresh mixin columns.
    tenant_id = issued_schedules.c.tenant_id
    created_at = issued_schedules.c.created_at
    updated_at = issued_schedules.c.updated_at

    if TYPE_CHECKING:
        id: Mapped[int]
        name: Mapped[str]
        launch_key: Mapped[str | None]
        launch_fingerprint: Mapped[str | None]
        launch_job_id: Mapped[int | None]
        cron_expr: Mapped[str]
        job_type: Mapped[str]
        payload: Mapped[dict[str, Any]]
        is_active: Mapped[bool]
        next_run_at: Mapped[datetime | None]
        last_run_at: Mapped[datetime | None]
        last_status: Mapped[str | None]
        last_error: Mapped[str | None]
        trigger_type: Mapped[BotTriggerType | None]
        trigger_config: Mapped[dict[str, Any] | None]
        action_type: Mapped[AgentActionType | None]
        rate_limit_per_hour: Mapped[int | None]
        cooldown_seconds: Mapped[int | None]
        dry_run: Mapped[bool]
        agent_scenario_id: Mapped[int | None]

    tenant: Mapped["Tenant"] = relationship("Tenant")
    # Keep archive navigation one-way. Source and scenario details must
    # not load the schedule store through automatically discovered fields.
    agent_scenario: Mapped["AgentScenario | None"] = relationship("AgentScenario")

    # Prefetched snapshot only. Persist additions through add_schedule_sources under admission locks.
    # Losing the last explicit link would widen selection to all active shared sources.
    sources: Mapped[list["SocialSource"]] = relationship("SocialSource", secondary=agent_task_sources, viewonly=True)

    def __str__(self) -> str:
        return f"{self.name} ({self.cron_expr})"
