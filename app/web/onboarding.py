"""Onboarding `/onboarding` — the first source and the first schedule.

A fresh workspace opens on an empty dashboard; this page is the guided way out
of it. Both forms POST to the existing create endpoints (`/sources`,
`/tasks`) carrying `next=/onboarding`, so "create" still has exactly one
implementation and the wizard cannot drift from the list pages.

Deliberately a checklist rather than a numbered stepper: each step shows
whether it is already done (an active source exists / a schedule exists) and
offers its form until it is. Nothing blocks reading the rest of the UI.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from sqlalchemy import func

from app.models import AgentTask, Source
from app.tasks.cron import cron_to_human

from .deps import render
from .tasks import _web_job_type_choices

router = APIRouter(prefix="/onboarding")

# The schedule presets the wizard offers, as real cron expressions — the create
# endpoint takes `cron_custom`, so the select can carry the value directly.
SCHEDULE_PRESETS: tuple[tuple[str, str], ...] = (
    ("0 9 * * *", "Каждый день в 09:00"),
    ("0 9 * * 1", "Каждый понедельник в 09:00"),
    ("0 */6 * * *", "Каждые 6 часов"),
    ("0 23 * * *", "Каждый день в 23:00"),
)


@router.get("")
@router.get("/")
async def onboarding(request: Request):
    """Checklist for a workspace that has no source or no schedule yet."""
    # No `tenant_id` predicate: the manager's guard already scopes the rows to
    # the workspace `TenantUIMiddleware` opened for this request.
    from datetime import date, timedelta

    sources_count = await Source.objects.filter(is_active=True).values(func.count(Source.id)).scalar(0)
    tasks_count = await AgentTask.objects.values(func.count(AgentTask.id)).scalar(0)

    from app.models.collection.platform import Platform
    from app.types import SourceType

    return render(
        request,
        "web/onboarding.html",
        section="onboarding",
        has_source=bool(sources_count),
        has_task=bool(tasks_count),
        platforms=await Platform.objects.order_by(Platform.id),
        source_types=[kind for kind in SourceType if kind != SourceType.SEARCH],
        job_types=_web_job_type_choices(),
        presets=SCHEDULE_PRESETS,
        cron_to_human=cron_to_human,
        # A collect/analyze task needs a content start date; the wizard defaults
        # to the last 30 days rather than forcing a bare empty input.
        default_start_date=date.today() - timedelta(days=30),
    )
