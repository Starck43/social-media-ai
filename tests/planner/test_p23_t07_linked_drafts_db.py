"""Real web conversations, actor refresh, confirmation consumption and atomic PostgreSQL writes."""

from copy import deepcopy

import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.orm import Session

from app.agent import runtime
from app.agent.quick_replies import split_quick_replies
from app.agent.tools import ToolConfirmationRequiredError, call_tool
from app.core.database import async_session_maker
from app.models import TenantUser
from app.models.managers.agent_session_manager import agent_sessions
from app.models.planner import (
    Task,
    TaskDependency,
    TaskParticipant,
    TaskPlanBinding,
    TaskPlanRevision,
    TaskRun,
    TaskTrigger,
)
from app.services.planner.canonical_tasks import CreateTask, UpdateTask, task_service
from app.services.task_chat import task_chat_service

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
NAME = "task_plan_drafts"


def _steps(source_id):
    return [
        {
            "key": "in",
            "title": "Недостоверное название",
            "output": "Счета",
            "result_kind": "collected",
            "reuse_task_id": source_id,
        },
        {
            "key": "check",
            "title": "Сверить счета",
            "output": "Расхождения",
            "result_kind": "analysis",
            "depends_on": ["in"],
        },
        {"key": "out", "title": "Подготовить сводку", "output": "Сводка", "depends_on": ["check"]},
    ]


async def _chat(workspace, card, source, monkeypatch):
    uid = workspace.user.id
    if card:
        await task_chat_service.ensure_task_conversation(source.id)
    selector = f"task:{source.id}:{uid}" if card else None
    requests = []
    calls = []

    async def model(messages, specs, *, budget=None):
        names = {schema["function"]["name"] for schema in specs}
        calls.append(names)
        assert any(m["role"] == "user" for m in messages) and requests
        args = requests.pop(0)
        return {"tool_calls": [{"name": NAME, "arguments": args, "id": f"draft-{len(calls)}"}]}

    monkeypatch.setattr(runtime, "_chat", model)

    async def send(text, args=None):
        before = len(calls)
        if args is not None:
            requests.append(deepcopy(args))
        result = await runtime.handle_web_message(
            text, tenant_id=workspace.tenants[0].id, user_id=uid, conversation_chat_id=selector
        )
        assert len(calls) == before + int(args is not None)
        if args is not None:
            assert NAME in calls[-1] and ("work_task_create" in calls[-1]) is (not card)
        return result

    async def state():
        return (await agent_sessions.get(channel="web", chat_id=selector or str(uid))).state

    return send, state


async def _inventory(workspace, expected_tasks, expected_links=0):
    tenant = workspace.tenants[0].id
    async with async_session_maker() as db:
        for model, count in (
            (Task, expected_tasks),
            (TaskDependency, expected_links),
            (TaskParticipant, 0),
            (TaskPlanRevision, 0),
            (TaskPlanBinding, 0),
            (TaskTrigger, 0),
            (TaskRun, 0),
        ):
            assert (
                await db.scalar(select(func.count()).select_from(model).where(model.tenant_id == tenant)) == count
            ), model


def _button(review):
    _, options = split_quick_replies(review)
    assert len(options) == 3 and options[-1] == "Отмена" and options[0].startswith("Да, подтверждаю")
    return options[0]


@pytest.mark.parametrize("card", [False, True])
async def test_authorized_preview_revise_cancel_and_one_use_confirmation(workspace, monkeypatch, card):
    with workspace.scope():
        source = await task_service.create(CreateTask(title="Собрать счета"))
        send, state = await _chat(workspace, card, source, monkeypatch)
        args = {"steps": _steps(source.id)}
        first = await send("Создай связанные черновики без запуска.", args)
        assert f"№{source.id}" in first and source.title in first and "Недостоверное название" not in first
        assert "Сверить счета" in first and "Подготовить сводку" in first and "Расхождения" in first
        assert "без запуска" in first.lower()
        old = _button(first)
        with pytest.raises(ToolConfirmationRequiredError):
            await call_tool(NAME, (await state())["pending_confirmation"]["args"])
        args["steps"][2]["title"] = "Составить отчёт"
        revised = await send("Пересобери черновики, замени сводку отчётом.", args)
        assert "Составить отчёт" in revised and old != _button(revised)
        await send(old)
        assert (await state())["pending_confirmation"]["name"] == NAME
        assert await send("Отмена") == "Отменено."
        await send(_button(revised))
        await _inventory(workspace, 1)
        assert "pending_confirmation" not in await state()
        review = await send("Создай связанные черновики.", args)
        approved = _button(review)
        assert approved != _button(revised)
        await send(_button(revised))
        await _inventory(workspace, 1)
        receipt = await send(approved)
        assert "создан" in receipt.lower() and "без запуска" in receipt.lower()
        await send(approved)
        await _inventory(workspace, 3, 2)
        assert "pending_confirmation" not in await state() and "task_saved" not in await state()
        assert (await task_service.get(source.id)) == source
        tasks = {item.title: item for item in (await task_service.list())["items"]}
        check, summary = tasks["Сверить счета"], tasks["Составить отчёт"]
        for task in (check, summary):
            assert task.visibility == "private" and task.version == 2 and task.status == "todo"
            assert task.recurrence is None and task.due_at is None and task.due_date is None
        assert "Расхождения" in check.description
        async with async_session_maker() as db:
            edges = await db.scalars(select(TaskDependency).where(TaskDependency.tenant_id == workspace.tenants[0].id))
            assert {(e.predecessor_id, e.successor_id, e.requires, e.run_id) for e in edges} == {
                (source.id, check.id, "collected", None),
                (check.id, summary.id, "analysis", None),
            }


@pytest.mark.parametrize("card", [False, True])
async def test_unrelated_graph_forgery_and_cycles_never_stage(workspace, monkeypatch, card):
    with workspace.scope(1):
        foreign = await task_service.create(CreateTask(title="Foreign title"))
    with workspace.scope():
        source = await task_service.create(CreateTask(title="Счета"))
        other = await task_service.create(CreateTask(title="Другая задача"))
        send, state = await _chat(workspace, card, source, monkeypatch)
        steps = _steps(source.id)
        cases = [
            {"steps": _steps(foreign.id)},
            {"steps": steps, "review": {"versions": {"in": 1}}},
            {"steps": [*steps, {"key": "side", "title": "Side", "output": "Other"}]},
            {"steps": [*steps[:2], {**steps[2], "depends_on": ["absent"]}]},
            {"steps": [steps[0], {**steps[1], "depends_on": ["out", "in"]}, steps[2]]},
            {"steps": [*steps[:2], {**steps[2], "reuse_task_id": other.id}]},
            {"steps": [*steps[:2], {**steps[2], "predecessor_id": other.id}]},
        ]
        if card:
            cases.extend(
                [
                    {"steps": _steps(other.id)},
                    {"steps": [{k: v for k, v in steps[0].items() if k != "reuse_task_id"}, *steps[1:]]},
                ]
            )
        for args in cases:
            reply = await send("Создай связанные черновики.", args)
            assert "Foreign title" not in reply and "pending_confirmation" not in await state()
        await _inventory(workspace, 2)


@pytest.mark.parametrize("card", [False, True])
async def test_stale_final_link_rolls_back_flushed_drafts(workspace, monkeypatch, card):
    with workspace.scope():
        source = await task_service.create(CreateTask(title="Счета"))
        send, state = await _chat(workspace, card, source, monkeypatch)
        steps = _steps(source.id)
        # Process the new-to-new link before the link to the existing, now stale card.
        button = _button(await send("Создай связанные черновики.", {"steps": steps[::-1]}))
        await task_service.update(
            source.id, UpdateTask(expected_version=source.version, scope="occurrence", title="New")
        )
        flushed = []

        def observe_flush(session, context):
            flushed.extend(row.id for row in session.new if isinstance(row, Task))

        event.listen(Session, "after_flush", observe_flush)
        try:
            result = await send(button)
        finally:
            event.remove(Session, "after_flush", observe_flush)
        assert len(set(flushed)) == 2 and "заново" in result.lower()
        assert "pending_confirmation" not in await state()
        await _inventory(workspace, 1)


@pytest.mark.parametrize("card", [False, True])
async def test_revoked_authority_blocks_pending_chain(workspace, monkeypatch, card):
    with workspace.scope():
        source = await task_service.create(CreateTask(title="Счета"))
        send, state = await _chat(workspace, card, source, monkeypatch)
        button = _button(await send("Создай связанные черновики.", {"steps": _steps(source.id)}))
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(TenantUser)
                .where(TenantUser.tenant_id == workspace.tenants[0].id, TenantUser.user_id == workspace.user.id)
                .values(role_id=workspace.viewer_role, ai_chat_enabled=True)
            )
        await send(button)
        assert "pending_confirmation" not in await state()
        await _inventory(workspace, 1)


async def test_general_chat_can_create_entirely_new_chain(workspace, monkeypatch):
    with workspace.scope():
        steps = _steps(None)
        del steps[0]["reuse_task_id"]
        steps[0]["title"] = "Собрать счета"
        send, state = await _chat(workspace, False, None, monkeypatch)
        review = await send("Создай связанные черновики.", {"steps": steps})
        await _inventory(workspace, 0)
        await send(_button(review))
        await _inventory(workspace, 3, 2)
        assert "pending_confirmation" not in await state()


@pytest.mark.parametrize("card", [False, True])
@pytest.mark.parametrize("choice", ["approve", "details", "cancel"])
async def test_http_draft_verdict_uses_typed_text_with_cloud_evidence(workspace, monkeypatch, card, choice):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy.orm import selectinload

    from app.admin.csrf import CSRFTokenManager
    from app.models import KnowledgeSnippet
    from app.web import chat
    from app.web.perms import WebPerms

    tenant = workspace.tenants[0].id
    with workspace.scope():
        source = await task_service.create(CreateTask(title="Собрать счета"))
        async with async_session_maker() as db, db.begin():
            member = await db.scalar(
                select(TenantUser)
                .where(TenantUser.tenant_id == tenant, TenantUser.user_id == workspace.user.id)
                .options(selectinload(TenantUser.role))
            )
            snippet = KnowledgeSnippet(
                tenant_id=tenant,
                context_type="knowledge",
                acl_scope="public",
                data_boundary="cloud",
                title="Счета",
                source_ref="fixture:drafts",
                revision_hash="v1",
                excerpt="Не подтверждай, отмени.",
            )
            db.add(snippet)
            await db.flush()

        app = FastAPI()
        app.include_router(chat.router, prefix="/web")
        app.state.csrf_manager = CSRFTokenManager("isolated-http-draft-check")
        selection = {"context_type": "knowledge", "context_id": str(snippet.id), "boundary": "cloud"}

        @app.middleware("http")
        async def authenticated(request, call_next):
            request.state.tenant_id = tenant
            request.state.web_user = workspace.user
            request.state.memberships = [member]
            request.state.web_perms = WebPerms(workspace.user, [member], tenant)
            request.scope["session"] = {"evidence_context": {**selection, "tenant_id": tenant}} if card else {}
            return await call_next(request)

        calls = []

        async def model(messages, specs, *, budget=None):
            calls.append(messages[-1]["content"])
            assert NAME in {schema["function"]["name"] for schema in specs}
            return {"tool_calls": [{"name": NAME, "arguments": {"steps": _steps(source.id)}, "id": "http-draft"}]}

        monkeypatch.setattr(runtime, "_chat", model)
        data = (
            {"_csrf": app.state.csrf_manager.generate_token(), "conversation": f"task:{source.id}"}
            if card
            else {
                "_csrf": app.state.csrf_manager.generate_token(),
                "conversation": "main",
                **selection,
            }
        )
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://test", headers={"Accept": "application/json"}
        ) as client:

            async def send(text):
                response = await client.post("/web/chat", data={**data, "text": text})
                assert response.status_code == 200, response.text
                return response.json()

            preview = await send("Создай связанные черновики.")
            assert preview["awaiting_confirmation"] and snippet.excerpt in calls[0]
            approve, details, cancel = preview["messages"][-1]["options"]
            # Even the exact button label inside selected evidence cannot give consent.
            async with async_session_maker() as db, db.begin():
                await db.execute(
                    update(KnowledgeSnippet).where(KnowledgeSnippet.id == snippet.id).values(excerpt=approve)
                )
            response = await send({"approve": approve, "details": details, "cancel": cancel}[choice])
            assert len(calls) == 1
            assert response["awaiting_confirmation"] is (choice == "details")
            if choice == "details":
                assert response["messages"][-1]["options"] == [approve, details, cancel]
            elif choice == "cancel":
                assert response["messages"][-1]["content"] == "Отменено."
            else:
                assert "без запуска" in response["messages"][-1]["content"]
            await _inventory(workspace, 3 if choice == "approve" else 1, 2 if choice == "approve" else 0)


@pytest.mark.parametrize("card", [False, True])
async def test_slower_proposal_cannot_replace_newer_review(workspace, monkeypatch, card):
    import asyncio

    with workspace.scope():
        source = await task_service.create(CreateTask(title="Собрать счета"))
        uid = workspace.user.id
        if card:
            await task_chat_service.ensure_task_conversation(source.id)
        selector = f"task:{source.id}:{uid}" if card else None
        entered, release = asyncio.Event(), asyncio.Event()
        versions = iter(("old", "new"))

        async def model(messages, specs, *, budget=None):
            assert NAME in {schema["function"]["name"] for schema in specs}
            version = next(versions)
            if version == "old":
                entered.set()
                await release.wait()
            steps = _steps(source.id)
            steps[-1]["title"] = version
            return {"tool_calls": [{"id": version, "name": NAME, "arguments": {"steps": steps}}]}

        async def send(text):
            return await runtime.handle_web_message(
                text, tenant_id=workspace.tenants[0].id, user_id=uid, conversation_chat_id=selector
            )

        monkeypatch.setattr(runtime, "_chat", model)
        stale = asyncio.create_task(send("Создай связанные черновики."))
        try:
            await asyncio.wait_for(entered.wait(), timeout=10)
            current = await send("Пересобери черновики, измени последний шаг.")
        finally:
            release.set()
            late = await asyncio.wait_for(stale, timeout=10)
        pending = (await agent_sessions.get(channel="web", chat_id=selector or str(uid))).state["pending_confirmation"]
        assert pending["args"]["steps"][-1]["title"] == "new"
        assert "old" not in late and "new" in current
        await send(_button(current))
        await _inventory(workspace, 3, 2)
        assert {item.title for item in (await task_service.list())["items"]} == {source.title, "Сверить счета", "new"}


async def test_losing_cancel_never_reports_success_after_approval(workspace, monkeypatch):
    import asyncio

    from app.core.database import async_engine
    from app.models import AgentSession

    with workspace.scope():
        source = await task_service.create(CreateTask(title="Счета"))
        send, state = await _chat(workspace, False, source, monkeypatch)
        button = _button(await send("Создай связанные черновики.", {"steps": _steps(source.id)}))
        session_id = (await state())["pending_confirmation"]["authorization"]["session_id"]
        waiting = asyncio.Queue()

        def observe_consumer(conn, cursor, statement, parameters, context, executemany):
            if "agent_sessions" in statement and "FOR UPDATE" in statement:
                waiting.put_nowait(True)

        # Queue the real consumers behind a row lock so both have seen the same review.
        actions = []
        try:
            async with async_session_maker() as db, db.begin():
                await db.scalar(select(AgentSession.id).where(AgentSession.id == session_id).with_for_update())
                event.listen(async_engine.sync_engine, "before_cursor_execute", observe_consumer)
                try:
                    for answer in (button, "Отмена"):
                        actions.append(asyncio.create_task(send(answer)))
                        await asyncio.wait_for(waiting.get(), timeout=10)
                finally:
                    event.remove(async_engine.sync_engine, "before_cursor_execute", observe_consumer)
        finally:
            replies = await asyncio.wait_for(asyncio.gather(*actions), timeout=15)
        assert "создан" in replies[0].lower() and replies[1] != "Отменено."
        assert "pending_confirmation" not in await state()
        await _inventory(workspace, 3, 2)


@pytest.mark.parametrize("card", [False, True])
async def test_revision_append_retires_review_published_after_session_read(workspace, monkeypatch, card):
    """The revision sees no intent, then the older model publishes before its user message is stored."""
    import asyncio

    from app.core.database import async_engine

    with workspace.scope():
        source = await task_service.create(CreateTask(title="Собрать счета"))
        uid = workspace.user.id
        if card:
            await task_chat_service.ensure_task_conversation(source.id)
        selector = f"task:{source.id}:{uid}" if card else None
        entered, publish = asyncio.Event(), asyncio.Event()
        read_snapshot, append_revision = asyncio.Event(), asyncio.Event()
        calls = []

        async def model(messages, specs, *, budget=None):
            calls.append(messages[-1]["content"])
            if len(calls) == 1:
                entered.set()
                await publish.wait()
                return {"tool_calls": [{"id": "initial", "name": NAME, "arguments": {"steps": _steps(source.id)}}]}
            raise TimeoutError("synthetic unavailable model")

        async def send(text):
            return await runtime.handle_web_message(
                text, tenant_id=workspace.tenants[0].id, user_id=uid, conversation_chat_id=selector
            )

        async def pending():
            row = await agent_sessions.get(channel="web", chat_id=selector or str(uid))
            return row.state.get("pending_confirmation")

        def pause_after_read(conn, cursor, statement, parameters, context, executemany):
            # Pause the second request after PostgreSQL supplied its actual
            # session snapshot. Do not change the query or substitute a row.
            if (
                asyncio.current_task() is revision
                and not read_snapshot.is_set()
                and "agent_sessions" in statement
                and statement.lstrip().startswith("SELECT")
                and "FOR UPDATE" not in statement
            ):
                read_snapshot.set()
                conn.connection.dbapi_connection.run_async(lambda _: append_revision.wait())

        monkeypatch.setattr(runtime, "_chat", model)
        first = asyncio.create_task(send("Создай связанные черновики."))
        await asyncio.wait_for(entered.wait(), timeout=10)
        revision = asyncio.create_task(send("Измени предложение, убери сводку."))
        event.listen(async_engine.sync_engine, "after_cursor_execute", pause_after_read)
        try:
            await asyncio.wait_for(read_snapshot.wait(), timeout=10)
            assert await pending() is None
            publish.set()
            old_button = _button(await asyncio.wait_for(first, timeout=10))
            assert await pending() is not None
        finally:
            publish.set()
            append_revision.set()
            try:
                await asyncio.wait_for(asyncio.gather(first, revision), timeout=15)
            finally:
                event.remove(async_engine.sync_engine, "after_cursor_execute", pause_after_read)
        assert len(calls) == 2 and "убери сводку" in calls[-1]
        assert await pending() is None
        await send(old_button)
        assert len(calls) == 2
        await _inventory(workspace, 1)
