"""Shared dependencies and router for the task web surface."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse, Response

from app.jobs.progress import read_snapshot
from app.jobs.recovery_policy import CANCELLED_BEFORE_START_ERROR, OPERATOR_CANCELLED_ERROR
from app.models import Job

from .deps import action_tenant_id, add_flash, ensure_csrf, guard_web, plural

router = APIRouter(prefix="/tasks")
__all__ = [name for name in globals() if not name.startswith("__")]
