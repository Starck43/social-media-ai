"""Isolated transport for testing retained write transactions and reversal.

Only test apps install these paths. Do not replace a production route or
override a permission dependency. Surface tests must use create_application.
"""

from fastapi import APIRouter
from httpx import ASGITransport, AsyncClient

from app.api.v1.entry import API_AUTH
from app.main import create_application
from app.schemas.task import TaskResponse
from tests.shared import legacy_api_writers as tasks
from tests.shared.legacy_web_writer import task_create


async def historical_api_client() -> AsyncClient:
    app = create_application()
    fixture = APIRouter(prefix="/api/v1/fixture-tasks", dependencies=API_AUTH)
    fixture.post("", response_model=TaskResponse, status_code=201)(tasks.create_task)
    fixture.patch("/{task_id}", response_model=TaskResponse)(tasks.update_task)
    fixture.patch("/{task_id}/pause")(tasks.pause_task)
    fixture.delete("/{task_id}", status_code=204)(tasks.delete_task)
    app.include_router(fixture)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver", follow_redirects=True)


def historical_web_client() -> AsyncClient:
    app = create_application()
    app.add_api_route("/web/fixture-tasks", task_create, methods=["POST"])
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver", follow_redirects=True)
