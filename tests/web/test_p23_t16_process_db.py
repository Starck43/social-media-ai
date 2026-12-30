"""Registered task card, PostgreSQL dependency projections and offline Chromium."""

import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
import pytest
from playwright.async_api import async_playwright, expect
from sqlalchemy import select

from app.core.database import async_session_maker
from app.main import create_application
from app.models.planner import Task, TaskDependency
from app.models.planner.task_run import TaskActivation
from app.services.commands.task_decisions import task_decision_service
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.dependencies import DependencyChange, DependencyEdit, dependency_service
from app.web.task_process import MAX_INSPECTIONS, MAX_TASKS
from tests.shared.web_session import session_cookie

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
ROOT = "https://testserver"


@asynccontextmanager
async def signed_in(workspace, *, viewer=False):
    transport = httpx.ASGITransport(app=create_application())
    async with httpx.AsyncClient(transport=transport, base_url=ROOT) as client:
        user = workspace.other_user if viewer else workspace.user
        client.cookies.set("session", session_cookie(user, workspace.tenants[0].id), domain="testserver.local")
        yield client


async def link(*edges):
    await dependency_service.apply(
        DependencyEdit(
            expected_versions={task.id: task.version for before, after, _ in edges for task in [before, after]},
            changes=[
                DependencyChange(operation="add", predecessor_id=a.id, successor_id=b.id, requires=condition)
                for a, b, condition in edges
            ],
        )
    )


async def test_private_edges_stop_traversal_and_other_components_stay_out(workspace):
    with workspace.scope():
        hidden = await task_service.create(CreateTask(title="Скрытая задача"))
        visible = await task_service.create(CreateTask(title="Проверка", visibility="workspace"))
        beyond = await task_service.create(CreateTask(title="За закрытой связью", visibility="workspace"))
        separate = await task_service.create(CreateTask(title="Отдельно", visibility="workspace"))
        await link((beyond, hidden, "success"), (hidden, visible, "rejected"))
    with workspace.scope(1):
        foreign = await task_service.create(CreateTask(title="Чужая задача", visibility="workspace"))
    async with signed_in(workspace, viewer=True) as client:
        for task in [hidden, foreign]:
            denied = await client.get(f"/web/tasks/{task.id}/process")
            assert denied.status_code == 404 and task.title not in denied.text
        result = await client.get(f"/web/tasks/{visible.id}/process")
        assert result.status_code == 200 and "no-store" in result.headers["cache-control"]
        assert "Предыдущая задача недоступна" in result.text
        assert "Отказ в согласовании" not in result.text
        assert f"/tasks/{hidden.id}" not in result.text and f"№{hidden.id}" not in result.text
        assert all(task.title not in result.text for task in [hidden, beyond, separate, foreign])
        empty = await client.get(f"/web/tasks/{beyond.id}/process")
        assert empty.status_code == 200 and "нет доступных связей" in empty.text
        assert hidden.title not in empty.text and visible.title not in empty.text
    async with signed_in(workspace) as client:
        result = await client.get(f"/web/tasks/{hidden.id}/process")
        assert result.status_code == 200 and "Отказ в согласовании" in result.text
        assert all(task.title in result.text for task in [hidden, beyond, visible])
        assert separate.title not in result.text


async def test_private_decisions_do_not_count_towards_visible_graph_size(workspace):
    with workspace.scope():
        root = await task_service.create(CreateTask(title="Согласовать", visibility="workspace"))
        reference = await task_decision_service.propose(
            root.id,
            expected_version=root.version,
            reviewer_id=workspace.user.id,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            reason="Внутреннее решение",
        )

        async def add_branches(count):
            branches = [
                await task_service.create(CreateTask(title=f"Ветка {i}", visibility="workspace")) for i in range(count)
            ]
            await dependency_service.apply(
                DependencyEdit(
                    expected_versions={task.id: task.version for task in [root, *branches]},
                    changes=[
                        DependencyChange(
                            operation="add",
                            predecessor_id=root.id,
                            successor_id=task.id,
                            requires="accepted",
                            decision_id=int(reference.split(":")[1]),
                        )
                        for task in branches
                    ],
                )
            )
            return branches

        branches = await add_branches(MAX_TASKS)
    async with signed_in(workspace, viewer=True) as client:
        result = await client.get(f"/web/tasks/{root.id}/process")
        assert result.status_code == 200 and "нет доступных связей" in result.text
        assert "Ветка" not in result.text and "Слишком много" not in result.text
        branch = await client.get(f"/web/tasks/{branches[0].id}/process")
        assert branch.status_code == 200 and "Предыдущая задача недоступна" in branch.text
        assert root.title not in branch.text and "Внутреннее решение" not in branch.text
    with workspace.scope():
        await add_branches(MAX_INSPECTIONS - MAX_TASKS)
    async with signed_in(workspace, viewer=True) as client:
        exhausted = await client.get(f"/web/tasks/{root.id}/process")
        assert exhausted.status_code == 200 and "Связанные задачи недоступны" in exhausted.text
        assert "Слишком много" not in exhausted.text and "Ветка" not in exhausted.text


async def test_over_limit_shows_no_partial_graph(workspace):
    with workspace.scope():
        root = await task_service.create(CreateTask(title="Начало"))
        branches = [await task_service.create(CreateTask(title=f"Ветка {i}")) for i in range(MAX_TASKS)]
        await link(*[(root, task, "success") for task in branches])
    async with signed_in(workspace) as client:
        result = await client.get(f"/web/tasks/{root.id}/process")
        assert result.status_code == 200 and "Слишком много" in result.text
        assert "data-process-node" not in result.text and "Ветка" not in result.text


@asynccontextmanager
async def chromium_page(client, width):
    async def serve(route):
        request = route.request
        if not request.url.startswith(ROOT + "/"):
            await route.abort()
            return
        headers = {"accept", "content-type", "origin", "referer", "x-requested-with", "x-app-user", "x-app-workspace"}
        response = await client.request(
            request.method,
            request.url,
            content=request.post_data_buffer or b"",
            headers={k: v for k, v in request.headers.items() if k in headers},
        )
        await route.fulfill(
            status=response.status_code,
            body=response.content,
            headers={
                k: v
                for k, v in response.headers.items()
                if k in {"content-type", "cache-control", "content-security-policy", "location"}
            },
        )

    async with async_playwright() as driver:
        browser = await driver.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE") or None)
        try:
            page = await browser.new_page(
                viewport={"width": width, "height": 844}, is_mobile=width < 600, has_touch=width < 600
            )
            page.set_default_timeout(10000)
            await page.route("**/*", serve)
            yield page
        finally:
            await browser.close()


@pytest.mark.parametrize("width", [1440, 390])
async def test_stages_in_task_card_are_navigable_and_inert(workspace, width):
    with workspace.scope():
        start, left, right, end = [
            await task_service.create(CreateTask(title=title))
            for title in ["Получить заявки", "Проверить <данные>", "Связаться с клиентом", "Закрыть заявку"]
        ]
        await link(
            (start, left, "success"), (start, right, "success"), (left, end, "accepted"), (right, end, "analysis")
        )

    async def snapshot():
        tenant = workspace.tenants[0].id
        async with async_session_maker() as db:
            versions = await db.execute(select(Task.id, Task.version).where(Task.tenant_id == tenant))
            edges = await db.scalars(select(TaskDependency.id).where(TaskDependency.tenant_id == tenant))
            activations = await db.scalars(select(TaskActivation.task_id).where(TaskActivation.tenant_id == tenant))
            return sorted(versions), sorted(edges), sorted(activations)

    with workspace.scope():
        before = await snapshot()
        assert len(before[1]) == 4 and not before[2]
    async with signed_in(workspace) as client, chromium_page(client, width) as page:
        writes = []
        page.on("request", lambda req: writes.append(urlsplit(req.url).path) if req.method == "POST" else None)
        card = f"{ROOT}/web/tasks/{left.id}?tab=manage"
        assert (await page.goto(card, wait_until="networkidle")).status == 200
        panel = page.locator("[data-task-process]")
        opener = panel.locator("summary")
        await opener.focus()
        await opener.press("Enter")
        stages = panel.get_by_role("list", name="Этапы выполнения")
        await expect(stages.get_by_role("heading")).to_have_text(["Этап 1", "Этап 2 · Параллельно", "Этап 3"])
        links = stages.get_by_role("link")
        await expect(links).to_have_text([f"№{t.id} · {t.title}" for t in [start, left, right, end]])
        await expect(links.nth(1)).to_have_attribute("aria-current", "page")
        await expect(stages).to_contain_text(f"Согласование · №{left.id} {left.title}")
        await expect(stages).to_contain_text(f"Результат анализа · №{right.id} {right.title}")
        await page.keyboard.press("Tab")
        await expect(links.first).to_be_focused()
        for key, index in [("ArrowDown", 1), ("ArrowRight", 2), ("End", 3), ("ArrowUp", 2), ("Home", 0)]:
            await page.keyboard.press(key)
            await expect(links.nth(index)).to_be_focused()
        for theme in ["light", "dark"]:
            await page.evaluate("mode => window.AppTheme.setMode(mode)", theme)
            assert await stages.evaluate(
                "e => e.scrollWidth <= e.clientWidth && e.getBoundingClientRect().right <= innerWidth"
            )
            boxes = await stages.locator("[data-process-node]").evaluate_all(
                "nodes => nodes.map(n => n.getBoundingClientRect().top)"
            )
            assert (boxes[1] == boxes[2]) == (width > 767)
        assert not [path for path in writes if path.startswith("/web/tasks/")]
        if width < 600:
            await links.last.tap()
        else:
            await links.last.press("Enter")
        await page.wait_for_url(f"{ROOT}/web/tasks/{end.id}?tab=manage")
    with workspace.scope():
        assert await snapshot() == before
