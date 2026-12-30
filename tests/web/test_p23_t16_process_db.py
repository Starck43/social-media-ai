"""Registered task card, PostgreSQL dependency projections and offline Chromium."""

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from playwright.async_api import async_playwright, expect
from sqlalchemy import delete, select

from app.core.database import async_session_maker
from app.core.pii import encrypt_pii
from app.core.tenant_context import tenant_scope
from app.jobs.dispatcher import _execute_claimed
from app.main import create_application
from app.models import CollectedItem, Source
from app.models.managers.job_manager import JobManager
from app.models.planner import Task, TaskDependency, TaskRun
from app.models.planner.task_run import TaskActivation
from app.models.tenancy.service_plan import SearchDailyUsage
from app.services.commands.task_decisions import task_decision_service
from app.services.planner.canonical_tasks import CreateTask, UpdateTask, task_service
from app.services.planner.dependencies import DependencyChange, DependencyEdit, ResultPin, dependency_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_run_prerequisites import activation_service
from app.services.task_run_triggers import task_trigger_service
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
        assert "data-process-decision" not in result.text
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
        # A leaf still needs to be able to detach from this oversized component.
        leaf = branches[0]
        url = f"/web/tasks/{leaf.id}/process"
        summary = await client.get(url)
        assert summary.status_code == 200 and "Слишком много" in summary.text
        assert "data-process-edit" in summary.text and "data-process-node" not in summary.text
        editor = await client.get(url + "?edit=1")
        assert editor.status_code == 200 and f"Связь с задачей №{root.id}" in editor.text
        assert "data-process-node" not in editor.text and 'value="remove"' in editor.text
        with workspace.scope():
            leaf = await task_service.get(leaf.id)
        payload = await process_form(client, root, leaf, operation="remove")
        assert (await client.post(url, data=payload)).status_code == 200
        assert "нет доступных связей" in (await client.get(url)).text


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
        # Playwright does not intercept subsequent hops on a redirected
        # request. Keep the activation POST and its real 303 GET inside ASGI.
        if response.status_code == 303 and "/activation/" in request.url:
            assert response.next_request.method == "GET" and str(response.next_request.url).startswith(
                ROOT + "/web/tasks/"
            )
            response = await client.send(response.next_request)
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


async def process_form(client, before, after, *, operation="add", requires="success"):
    card = await client.get(f"/web/tasks/{after.id}")
    assert card.status_code == 200
    return {
        "_csrf": re.search(r'name="_csrf" value="([^"]+)"', card.text)[1],
        "operation": operation,
        "predecessor": f"{before.id}:{before.version}",
        "expected_version": str(after.version),
        "requires": requires,
    }


async def test_mutation_rechecks_roles_versions_input_and_cycles(workspace):
    with workspace.scope():
        start, end = [
            await task_service.create(CreateTask(title=name, visibility="workspace")) for name in ("Начало", "Конец")
        ]
        await link((start, end, "success"))
        end = await task_service.get(end.id)
    url = f"/web/tasks/{start.id}/process"
    async with signed_in(workspace, viewer=True) as viewer:
        read = await viewer.get(url + "?edit=1")
        assert read.status_code == 200 and "data-process-edit" not in read.text and "<form" not in read.text
        payload = await process_form(viewer, end, start)
        assert (await viewer.post(url, data=payload)).status_code == 403
    async with signed_in(workspace) as client:
        payload = await process_form(client, end, start)
        assert (await client.post(url, data={**payload, "_csrf": ""})).status_code == 403
        assert (await client.post(url, data={**payload, "operation": ["add", "edit"]})).status_code == 403
        for bad in [{"predecessor": "2147483648:1"}, {"expected_version": "2147483648"}, {"pin": "forged"}]:
            assert (await client.post(url, data={**payload, **bad})).status_code == 400
        cycle = await client.post(url, data=payload)
        assert cycle.status_code == 409 and "цикла" in cycle.text
        with workspace.scope():
            await task_service.update(
                end.id, UpdateTask(scope="occurrence", expected_version=end.version, title="Изменилось")
            )
        stale = await client.post(url, data=payload)
        assert stale.status_code == 409 and "изменилась" in stale.text
    with workspace.scope():
        assert (await task_service.get(start.id)).version == start.version
        assert not (await dependency_service.inspect(start.id)).requirements


async def test_edit_preserves_review_and_cannot_probe_redacted_links(workspace):
    with workspace.scope():
        parent, child, unrelated = [
            await task_service.create(CreateTask(title=title)) for title in ("Решение", "Ветка", "Другое")
        ]
        reference = await task_decision_service.propose(
            parent.id,
            expected_version=parent.version,
            reviewer_id=workspace.user.id,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            reason="Скрытый текст решения",
        )
        decision_id = int(reference.split(":")[1])
        await dependency_service.apply(
            DependencyEdit(
                expected_versions={parent.id: parent.version, child.id: child.version},
                changes=[
                    DependencyChange(
                        operation="add",
                        predecessor_id=parent.id,
                        successor_id=child.id,
                        requires="accepted",
                        decision_id=decision_id,
                    )
                ],
            )
        )
        child = await task_service.get(child.id)
    url = f"/web/tasks/{child.id}/process"
    async with signed_in(workspace) as client:
        editor = await client.get(url + "?edit=1")
        assert "Привязанное решение сохранится" in editor.text and "Скрытый текст" not in editor.text
        graph = await client.get(url)
        assert f"/web/tasks/{parent.id}?tab=manage#task-decisions-card" in graph.text
        assert "Ожидание" in graph.text and "Скрытый текст" not in graph.text
        payload = await process_form(client, parent, child, operation="edit", requires="rejected")
        assert (await client.post(url, data={**payload, "requires": "success"})).status_code == 400
        assert (await client.post(url, data=payload)).status_code == 200
        assert (await client.post(url, data=payload)).status_code == 409
        with workspace.scope():
            async with async_session_maker() as db:
                edge = await db.scalar(select(TaskDependency).where(TaskDependency.successor_id == child.id))
                assert edge.decision_id == decision_id and edge.requires == "rejected"
            await task_service.update(
                parent.id, UpdateTask(scope="occurrence", expected_version=parent.version, title="Скрытая связь")
            )
            parent, child = await task_service.get(parent.id), await task_service.get(child.id)
        hidden = await client.get(url + "?edit=1")
        assert parent.title not in hidden.text and "data-process-change" not in hidden.text
        graph = await client.get(url)
        assert "Предыдущая задача недоступна" in graph.text and "data-process-decision" not in graph.text
        for before, operation in [(parent, "edit"), (parent, "remove"), (parent, "add"), (unrelated, "add")]:
            forged = await process_form(client, before, child, operation=operation)
            response = await client.post(url, data=forged)
            assert response.status_code == 400 and response.json() == {
                "error": "Связь недоступна. Проверьте задачи и условие."
            }
    with workspace.scope():
        assert (await task_service.get(child.id)).version == child.version


def collection_plan(source):
    return {
        "version": 1,
        "bindings": [
            {"name": "vk", "capability": "vk.posts.read", "resource_id": source, "vk_access": {"mode": "api"}}
        ],
        "steps": [
            {
                "name": "collect",
                "operation": "social.collect",
                "bindings": ["vk"],
                "window": {"type": "rolling", "days": 7},
            }
        ],
    }


async def test_saved_result_cannot_be_silently_replaced(workspace, vk_sources):
    source = vk_sources[0]
    tenant = workspace.tenants[0].id
    plan = collection_plan(source)
    with workspace.scope():
        parent, child = [await task_service.create(CreateTask(title=t)) for t in ("Материалы", "Проверка")]
        await execution_plan_service.publish(parent.id, parent.version, json.dumps(plan))
        parent = await task_service.get(parent.id)
        async with async_session_maker() as db, db.begin():
            item = CollectedItem(tenant_id=tenant, source_id=source, content_hash=uuid4().hex, text="Закрытый материал")
            db.add(item)
            await db.flush()
            run = TaskRun(
                tenant_id=tenant,
                task_id=parent.id,
                revision=1,
                principal_id=workspace.user.id,
                manual_actor_id=workspace.user.id,
                request_key=uuid4().hex,
                fingerprint=uuid4().hex,
                status="done",
                effective_at=datetime.now(timezone.utc),
                admitted_inputs_encrypted=encrypt_pii(json.dumps({"plan": plan, "resources": []})),
                checkpoint_encrypted=encrypt_pii("private checkpoint"),
                result={
                    "artifacts": {"collect": [{"kind": "collected", "id": item.id, "source_ids": [source]}]},
                    "coverage": "complete",
                    "steps": {"collect": {"status": "done", "count": 1}},
                },
            )
            db.add(run)
            await db.flush()
            pin = ResultPin(revision=1, run_id=run.id, artifact_id=item.id)
        await dependency_service.apply(
            DependencyEdit(
                expected_versions={parent.id: parent.version, child.id: child.version},
                changes=[
                    DependencyChange(
                        operation="add", predecessor_id=parent.id, successor_id=child.id, requires="collected", pin=pin
                    )
                ],
            )
        )
        child = await task_service.get(child.id)
    url = f"/web/tasks/{child.id}/process"
    async with signed_in(workspace) as client:
        editor = await client.get(url + "?edit=1")
        assert "Закреплён конкретный результат" in editor.text and "Закрытый материал" not in editor.text
        payload = await process_form(client, parent, child, operation="edit", requires="collected")
        assert (await client.post(url, data={**payload, "requires": "success"})).status_code == 400
        assert (await client.post(url, data=payload)).status_code == 200
    with workspace.scope():
        resolved = (await dependency_service.inspect(child.id)).requirements[0].resolved
        assert resolved.model_dump() == {**pin.model_dump(), "kind": "collected", "task_id": parent.id}
    async with signed_in(workspace) as client:
        results_url = f"/web/tasks/{parent.id}/results?run_id={run.id}"
        graph = await client.get(url)
        assert results_url in graph.text and "Закрытый материал" not in graph.text
        assert (await client.get(results_url)).status_code == 200
        with workspace.scope():
            async with async_session_maker() as db, db.begin():
                (await db.get(Source, source)).is_active = False
        revoked = await client.get(url)
        assert "Предыдущая задача недоступна" in revoked.text
        assert parent.title not in revoked.text and "data-process-result" not in revoked.text


@pytest.mark.parametrize("width", [1440, 390])
async def test_edit_from_card_keyboard_touch_and_remove_confirmation(workspace, width):
    with workspace.scope():
        parent, child = [await task_service.create(CreateTask(title=t)) for t in ("Заявки", "Проверка")]
    async with signed_in(workspace) as client, chromium_page(client, width) as page:
        card = f"{ROOT}/web/tasks/{child.id}?tab=manage&process=1"
        assert (await page.goto(card, wait_until="networkidle")).status == 200
        panel = page.locator("[data-task-process]")
        edit = panel.get_by_role("button", name="Изменить связи")
        await edit.click()
        picker = panel.get_by_role("button", name="Предыдущая задача")
        if width < 600:
            await picker.tap()
            await panel.get_by_role("option", name="Заявки").tap()
        else:
            await picker.press("ArrowDown")
            await page.keyboard.press("Enter")
        add = panel.get_by_role("button", name="Добавить связь")
        await expect(add).to_be_enabled()
        async with page.expect_navigation(wait_until="networkidle"):
            await add.click()
        await expect(panel).to_contain_text(f"Завершение задачи · №{parent.id} {parent.title}")
        await edit.click()
        condition = panel.get_by_role("button", name=f"Условие для задачи №{parent.id}")
        await condition.click()
        await panel.get_by_role("option", name="Согласование", exact=True).click()
        async with page.expect_navigation(wait_until="networkidle"):
            await panel.get_by_role("button", name="Сохранить условие").click()
        await page.reload(wait_until="networkidle")
        await expect(panel).to_contain_text(f"Согласование · №{parent.id} {parent.title}")
        await edit.click()
        remove = panel.get_by_role("button", name="Удалить связь")
        await remove.click()
        await page.locator("[data-confirm-cancel]").click()
        await expect(remove).to_be_focused()
        with workspace.scope():
            assert (await task_service.get(child.id)).version == child.version + 2
        await remove.click()
        async with page.expect_navigation(wait_until="networkidle"):
            await page.locator("[data-confirm-accept]").click()
        await expect(panel).to_contain_text("нет доступных связей")
    with workspace.scope():
        assert (await task_service.get(child.id)).version == child.version + 3
        assert (await task_service.get(parent.id)).version == parent.version
        assert not (await dependency_service.inspect(child.id)).requirements
        async with async_session_maker() as db:
            tenant = workspace.tenants[0].id
            assert await db.scalar(select(TaskActivation.task_id).where(TaskActivation.tenant_id == tenant)) is None
            assert await db.scalar(select(TaskRun.id).where(TaskRun.tenant_id == tenant)) is None


@pytest.fixture
async def activation_usage(workspace):
    # The usage ledger outlives the synthetic holder created for this test.
    holder = workspace.user.id
    try:
        yield
    finally:
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(SearchDailyUsage).where(SearchDailyUsage.holder_id == holder))


@pytest.mark.usefixtures("activation_usage")
@pytest.mark.parametrize("width", [1440, 390])
async def test_live_activation_recovery_and_confirm_replay(workspace, vk_sources, width):
    tenant = workspace.tenants[0].id
    plan = collection_plan(vk_sources[0])
    with workspace.scope():
        parent = await task_service.create(CreateTask(title="Проверка источника", visibility="workspace"))
        child = await task_service.create(CreateTask(title="Сбор", visibility="workspace"))
        await execution_plan_service.publish(child.id, child.version, json.dumps(plan))
        child = await task_service.get(child.id)
        await link((parent, child, "success"))
        child = await task_service.get(child.id)

    async def tick():
        with tenant_scope(tenant):
            await task_trigger_service.tick(tenant, datetime.now(timezone.utc))

    async def runs():
        with workspace.scope():
            async with async_session_maker() as db:
                return (await db.scalars(select(TaskRun).where(TaskRun.task_id == child.id).order_by(TaskRun.id))).all()

    path = f"/web/tasks/{child.id}"
    card = f"{ROOT}{path}?tab=manage&process=1"
    async with signed_in(workspace, viewer=True) as viewer:
        denied = await viewer.get(path + "/process")
        assert denied.status_code == 200 and "data-process-activation" not in denied.text
        assert "Нет права управлять" in denied.text
    async with signed_in(workspace) as client, chromium_page(client, width) as page:
        panel = page.locator("[data-task-process]")
        active = page.locator("[data-task-activation]")

        async def confirm(operation):
            target = f"{path}/activation/{operation}"
            await panel.locator("[data-process-activation]").click()
            await page.wait_for_url(re.compile(r"#activation-heading$"))
            await expect(active).to_be_visible()
            await active.locator(f'form[action="{target}/preview"] button').click()
            form = page.locator(f'form[action="{target}"]')
            await expect(form).to_be_visible()
            payload = await form.evaluate("f => Object.fromEntries(new FormData(f))")
            with workspace.scope():
                before = (await task_service.get(child.id)).version
            async with page.expect_navigation(wait_until="networkidle"):
                await form.locator("button[type=submit]").click()
            # Replay the exact signed confirmation via the registered POST.
            assert (await client.post(target, data=payload)).status_code == 303
            with workspace.scope():
                assert (await task_service.get(child.id)).version == before + 1
            assert (await page.goto(card, wait_until="networkidle")).status == 200

        assert (await page.goto(card, wait_until="networkidle")).status == 200
        await expect(panel).to_contain_text("нужно отдельное подтверждение")
        assert await panel.locator("form").count() == 0
        assert await panel.evaluate("p => p.scrollWidth <= p.clientWidth + 1")
        await confirm("activate")
        await expect(panel).to_contain_text("Ждём завершения предыдущих задач")
        assert not await runs()
        if width == 390:
            await confirm("cancel")
            await expect(panel).to_contain_text("Запуск отменён")
            await expect(panel.locator("[data-process-activation]")).to_have_count(0)
            with workspace.scope():
                await task_service.complete(parent.id, parent.version)
            await tick()
            assert not await runs()
            return
        with workspace.scope():
            await task_service.complete(parent.id, parent.version)
        await asyncio.gather(tick(), tick())
        (first,) = await runs()
        with workspace.scope():
            current = await task_service.get(child.id)
            await task_service.update(
                child.id, UpdateTask(scope="occurrence", expected_version=current.version, title="Изменённый сбор")
            )
        # The worker must refuse the changed activation before any provider step.
        job = await JobManager.claim_job(first.job_id)
        assert job and job.task_run_id == first.id
        assert (await _execute_claimed(job))["status"] == "failed"
        await panel.get_by_role("button", name="Обновить состояние").click()
        await expect(panel).to_contain_text("Не удалось выполнить задачу")
        await expect(panel).to_contain_text("Условие выполнено")
        await expect(panel.get_by_role("link", name="К возобновлению")).to_be_visible()
        await confirm("retry")
        await asyncio.gather(tick(), tick())
        failed, retried = await runs()
        assert failed.id == first.id and failed.result["code"] == "activation_changed"
        assert retried.status == "pending" and retried.job_id != failed.job_id
        with workspace.scope():
            await task_run_service.cancel_run(child.id, retried.id)
            assert (await activation_service.status(child.id))["operations"] == ()
        await tick()
        assert len(await runs()) == 2


async def test_card_scope_covers_root_neighbors_picker_and_writes(workspace):
    with workspace.scope():
        source, hidden, target, separate = [
            await task_service.create(CreateTask(title=name, visibility="workspace"))
            for name in ("Начало", "Внешняя задача", "Следующая", "Независимая")
        ]
        await link((source, hidden, "success"), (hidden, target, "rejected"))
        async with async_session_maker() as db, db.begin():
            (await db.get(Task, hidden.id)).recurrence_source = "legacy_agent"
        target = await task_service.get(target.id)
    async with signed_in(workspace, viewer=True) as viewer:
        # The viewer can see planner workspace tasks but not this card.
        assert (await viewer.get(f"/web/tasks/{hidden.id}")).status_code == 403
        denied = await viewer.get(f"/web/tasks/{hidden.id}/process")
        assert denied.status_code == 403 and hidden.title not in denied.text
        for task in source, target:
            graph = await viewer.get(f"/web/tasks/{task.id}/process")
            assert graph.status_code == 200
            assert hidden.title not in graph.text and f"/web/tasks/{hidden.id}" not in graph.text
            assert "Отказ в согласовании" not in graph.text and "data-process-status" not in graph.text
    async with signed_in(workspace) as client:
        assert (await client.get(f"/web/tasks/{hidden.id}/process")).status_code == 404
        picker = await client.get(f"/web/tasks/{separate.id}/process?edit=1")
        assert picker.status_code == 200 and source.title in picker.text and hidden.title not in picker.text
        assert "Предыдущая задача недоступна" in (await client.get(f"/web/tasks/{target.id}/process")).text
        for task, operation in [(target, "edit"), (target, "remove"), (separate, "add")]:
            payload = await process_form(client, hidden, task, operation=operation)
            payload["predecessor"] = f"{hidden.id}:{hidden.version + 1}"
            denied = await client.post(f"/web/tasks/{task.id}/process", data=payload)
            assert denied.status_code == 400 and hidden.title not in denied.text
        payload = await process_form(client, source, separate)
        payload["expected_version"] = str(hidden.version + 1)
        assert (await client.post(f"/web/tasks/{hidden.id}/process", data=payload)).status_code == 400
    with workspace.scope():
        assert (await task_service.get(target.id)).version == target.version
        assert not (await dependency_service.inspect(separate.id)).requirements


async def test_cancelled_predecessor_blocks_activation_links(workspace, vk_sources):
    with workspace.scope():
        parent = await task_service.create(CreateTask(title="Проверить"))
        child = await task_service.create(CreateTask(title="Загрузить"))
        await execution_plan_service.publish(child.id, child.version, json.dumps(collection_plan(vk_sources[0])))
        child = await task_service.get(child.id)
        await link((parent, child, "success"))
        await task_service.update(
            parent.id, UpdateTask(scope="occurrence", expected_version=parent.version, status="cancelled")
        )
    async with signed_in(workspace) as client:
        graph = await client.get(f"/web/tasks/{child.id}/process")
        assert graph.status_code == 200 and "Предыдущая задача отменена" in graph.text
        assert "data-process-activation" not in graph.text
        card = await client.get(f"/web/tasks/{child.id}")
        assert card.status_code == 200 and "Предыдущая задача отменена" in card.text
        assert "/activation/activate/preview" not in card.text and "/activation/retry/preview" not in card.text
