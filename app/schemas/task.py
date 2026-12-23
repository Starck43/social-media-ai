"""Legacy task responses and side-effect-free plan preview."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field


class TaskPlanPreviewRequest(BaseModel):
    """A pure preview; accepting this body never saves or runs a task."""

    job_type: str = Field(..., pattern="^(collect|analyze)$")
    task_plan: dict[str, Any]


class TaskPlanPreviewResponse(BaseModel):
    """Canonical task input returned by the shared plan parser."""

    task_plan: dict[str, Any]
    collection: dict[str, Any]
    warnings: list[str] = Field(default_factory=list)
    entitlements: dict[str, Any] = Field(default_factory=dict)
    vk_access: dict[str, Any] = Field(default_factory=dict)


class TaskResponse(BaseModel):
    """Response body for a task."""

    id: int
    name: str
    cron_expr: str
    job_type: str
    payload: dict[str, Any]
    is_active: bool
    next_run_at: Optional[datetime] = None
    last_run_at: Optional[datetime] = None
    last_status: Optional[str] = None
    last_error: Optional[str] = None
    agent_scenario_id: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True
