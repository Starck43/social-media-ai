"""Preserve bookmarks and the permission-filtered historical evidence reader."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from fastapi.responses import RedirectResponse

from app.services.knowledge.workspace import snippet_rows
from app.web.deps import perms_can, render

router = APIRouter()


@router.get("/followups")
async def followups_page(request: Request, boundary: str = Query("cloud", pattern="^(local_only|company|cloud)$")):
    """A bookmark never creates a commitment, reminder or permission grant."""
    # The section middleware checks scheduling, then the list checks planner.
    if perms_can(request, "agenttask", "view") and perms_can(request, "plannertask", "view"):
        url = f"/tasks?filter=commitments&boundary={boundary}"
    else:
        url = f"/knowledge/followups?boundary={boundary}"
    return RedirectResponse(url, status_code=303, headers={"Cache-Control": "private, no-store"})


@router.get("/knowledge/followups")
async def followup_evidence(request: Request, boundary: str = Query("cloud", pattern="^(local_only|company|cloud)$")):
    """Keep snippets without a task accessible under the original source ACL."""
    response = render(
        request,
        "web/followups.html",
        evidence_rows=await snippet_rows("followup", boundary),
        boundary=boundary,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response
