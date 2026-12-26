"""Guide source setup and open the canonical task editor."""

from __future__ import annotations

from fastapi import APIRouter, Request
from sqlalchemy import func

from app.models import Source
from app.services.planner.canonical_tasks import task_service

from .deps import render

router = APIRouter(prefix="/onboarding")


@router.get("")
@router.get("/")
async def onboarding(request: Request):
    """Only a card visible to this member completes the task step."""
    try:
        has_task = bool((await task_service.list(limit=1))["items"])
    except PermissionError:
        has_task = False
    sources_count = (
        await Source.objects.filter(Source.in_directory(), is_active=True).values(func.count(Source.id)).scalar(0)
    )

    from app.models.collection.platform import Platform
    from app.types import SourceType

    return render(
        request,
        "web/onboarding.html",
        section="onboarding",
        has_source=bool(sources_count),
        has_task=has_task,
        platforms=await Platform.objects.order_by(Platform.id),
        source_types=[kind for kind in SourceType if kind != SourceType.SEARCH],
    )
