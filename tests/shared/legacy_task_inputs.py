"""Pre-retirement v1 write bodies and date payloads for historical comparisons only."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field


class TaskCreate(BaseModel):
    """Request body for creating a task."""

    name: str = Field(..., min_length=1, max_length=100)
    cron_expr: Optional[str] = Field(None, min_length=1)
    job_type: str = Field(..., pattern="^(collect|digest|prune|analyze|learn|reflect)$")
    payload: dict[str, Any] = Field(default_factory=dict)
    # Selection (`docs/connectors/COLLECTION.md#task-selection-contract`): top-level too, because they
    # are a task property, not an opaque blob. The API merges them into
    # `payload` through the same writer the web form and CLI use.
    tracked_users: Optional[list[str]] = Field(
        None, description="Authors whose items are analysed: platform:external_id. Empty = the sources' own items."
    )
    keywords_list: Optional[list[str]] = Field(None, description="Phrases an item must contain to be analysed.")
    keywords_match: Optional[str] = Field(None, pattern="^(any|all)$")
    collection: Optional[dict[str, Any]] = Field(
        None,
        description=(
            "Task-owned collection intent: content_types, engagement_types, limit, queries, city, "
            "discovery, comments, candidates, date_window. Omit to keep the payload's block."
        ),
    )
    task_plan: Optional[dict[str, Any]] = Field(
        None,
        description=(
            "Optional canonical social task plan: goal, platforms, explicit source_scope, collection, "
            "fixed/rolling window, scenario and once/schedule trigger. New plans must not encode scope "
            "implicitly through an empty source_ids list."
        ),
    )
    agent_scenario_id: Optional[int] = None
    source_ids: list[int] = Field(default_factory=list)
    is_active: bool = True


class TaskUpdate(BaseModel):
    """Request body for updating a task — only provided fields are changed."""

    name: Optional[str] = Field(None, max_length=100)
    cron_expr: Optional[str] = None
    job_type: Optional[str] = None
    payload: Optional[dict[str, Any]] = None
    tracked_users: Optional[list[str]] = Field(
        None, description="Authors whose items are analysed: platform:external_id. Empty list clears the filter."
    )
    keywords_list: Optional[list[str]] = Field(None, description="Phrases an item must contain.")
    keywords_match: Optional[str] = Field(None, pattern="^(any|all)$")
    collection: Optional[dict[str, Any]] = Field(
        None,
        description=(
            "Task-owned collection intent. Omit to keep the stored block; null clears it; "
            "an object replaces it and is validated through the shared parser."
        ),
    )
    task_plan: Optional[dict[str, Any]] = Field(
        None,
        description=("Optional canonical social task plan. Omit to preserve the existing plan."),
    )
    agent_scenario_id: Optional[int] = None
    source_ids: Optional[list[int]] = None
    is_active: Optional[bool] = None


class TaskRunRequest(BaseModel):
    """Request body for running a task immediately."""

    payload: Optional[dict[str, Any]] = None


class TaskPlanRunRequest(BaseModel):
    """Explicit social one-off launch; separate from the legacy query route."""

    job_type: str = Field("analyze", pattern="^(collect|analyze)$")
    task_plan: dict[str, Any]
    request_id: str = Field(..., min_length=1, max_length=128)


def build_dates_payload(start_date, end_date=None, force_refresh: bool = True) -> dict:
    """The payload keys a collect/analyze run needs for its date window.

    Mirrors the CLI: `force_refresh` plus `cli_dates` with the explicit
    bounds, so a fresh source is not drained from the first post. The CLI
    always refreshes (its whole point is a one-off full window); the web
    passes the operator's checkbox so it can run incrementally instead.
    """
    cli_dates: dict[str, str] = {}
    if start_date:
        cli_dates["start_date"] = str(start_date)
    if end_date:
        cli_dates["end_date"] = str(end_date)
    payload: dict[str, Any] = {"force_refresh": bool(force_refresh)}
    if cli_dates:
        payload["cli_dates"] = cli_dates
    return payload
