"""Reversible human/agent editing over the same canonical task services."""

from starlette.responses import JSONResponse, RedirectResponse

from app.core.database import async_session_maker
from app.services.planner.canonical_tasks import UpdateTask, task_service
from app.services.planner.contracts import TaskReschedule
from app.services.planner.tasks import PlannerConflict
from app.services.task_editor_drafts import read_draft, save_draft
from app.types import ActionType


async def compose_get(request, task_id):
    from app.web.task_editor import load_editor_task
    from app.web.task_surface import _render_create

    async with async_session_maker() as session:
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        row = await task_service._task(session, task_id, identity)
        if not await task_service._can_edit(session, row, identity) or row.status in {"done", "cancelled"}:
            raise PermissionError("task_update_denied")
        task = await task_service.get(task_id, session=session)
    draft = await read_draft(task_id)
    try:
        _, plan_values = await load_editor_task(task_id)
    except ValueError:
        # Never replace an unsupported agent plan from a simplified form.
        plan_values = {"plan_readonly": "yes"}
    values = {**plan_values, **draft}
    from app.services.workspace.task_hub import _deadline_fields

    values.setdefault("task_type", "manual")
    if values.get("plan_readonly"):
        values["task_type"] = "manual"
    values.update(
        title=task.title,
        description=task.description,
        priority=task.priority,
        visibility=task.visibility,
        assignee_id=str(task.assignee_id or ""),
        **_deadline_fields(task),
    )
    values["due_date"] = values.pop("due_input")
    values["due_time"] = values.pop("due_time_input")
    return await _render_create(request, None, None, "cloud", None, task=task, form=values, compose=True)


async def save_existing(request, task_id):
    from app.tasks.cron import resolve_tz
    from app.web.task_editor import prepare_plan
    from app.web.task_surface import _deadline, _form_checked

    form = await request.form()
    _form_checked(request, form, repeated=("source_ids",))
    intent = form.get("intent", "save")
    timezone_name = resolve_tz(getattr(request.state, "tenant", None))
    if intent == "scenario":
        from app.web.task_editor import load_editor_task
        from app.web.task_surface import _save_editor_scenario

        task, _ = await load_editor_task(task_id)
        if int(form.get("expected_version", "")) != task.version:
            raise PlannerConflict("task_stale")
        return await _save_editor_scenario(request, form, task=task, compose=True)
    if intent == "delegate":
        from app.services.task_editor_drafts import clean_fields

        clean_fields(form)
        from app.services.task_chat import task_chat_service

        action = await task_chat_service.open_task_chat(task_id)
        if not action.delegation:
            raise PermissionError("agent_assistance_unavailable")
    if intent not in {"save", "delegate", "preview", "publish"}:
        raise ValueError("invalid_editor_intent")
    async with async_session_maker() as session, session.begin():
        task = await task_service.get(task_id, session=session)
        version = int(form.get("expected_version", ""))
        if version != task.version:
            raise PlannerConflict("task_stale")
        if intent == "publish":
            from app.web.task_editor import load_editor_task

            await load_editor_task(task_id)
            await prepare_plan(session, task, form, confirmation=form.get("confirmation", ""))
        else:
            due_at, due_day = _deadline(form.get("due_date", ""), form.get("due_time", ""), timezone_name)
            sharing = {}
            selected_assignee = int(form["assignee_id"]) if form.get("assignee_id") else None
            if selected_assignee != task.assignee_id:
                sharing["assignee_id"] = selected_assignee
            if form.get("visibility", "private") != task.visibility:
                sharing["visibility"] = form.get("visibility", "private")
            changes = UpdateTask(
                expected_version=version,
                scope="occurrence",
                title=form.get("title", ""),
                description=form.get("description", ""),
                priority=form.get("priority", "medium"),
                **sharing,
            )
            task = await task_service.update(task_id, changes, session=session)
            task = await task_service.reschedule(
                task_id,
                TaskReschedule(
                    expected_version=task.version,
                    scope="occurrence",
                    due_at=due_at,
                    due_date=due_day,
                    timezone=timezone_name,
                ),
                session=session,
            )
            if intent == "preview":
                from app.web.task_editor import load_editor_task

                # Reject unsupported current plans before any replacement.
                await load_editor_task(task_id)
                preview = await prepare_plan(session, task, form)
    if intent in {"preview", "publish"}:
        if intent == "preview":
            from app.web.task_surface import _render_create

            return await _render_create(
                request, None, None, "cloud", None, task=task, form=form, compose=True, preview=preview, step="review"
            )
        return RedirectResponse(f"/web/tasks/{task_id}", status_code=303)
    if intent == "delegate":
        return await delegate_response(task, form)
    # Keep manual save available without granting or requiring AI access.
    return RedirectResponse(f"/web/tasks/{task_id}", status_code=303)


async def delegate_response(task, form):
    try:
        await save_draft(task.id, task.version, form)
    except (PermissionError, PlannerConflict, ValueError):
        # The Task has committed. Return its identity even when chat access was
        # revoked in the meantime, so retrying cannot create another task.
        return JSONResponse(
            {
                "task_id": task.id,
                "version": task.version,
                "manual_href": f"/web/tasks/{task.id}/compose?embedded=1",
                "card_href": f"/web/tasks/{task.id}",
                "error": "Задача сохранена, но разговор пока недоступен. Проверьте доступ и повторите передачу.",
            },
            status_code=409,
        )
    return JSONResponse(
        {
            "task_id": task.id,
            "version": task.version,
            "chat_href": f"/web/chat?conversation=task:{task.id}&embedded=1",
            "manual_href": f"/web/tasks/{task.id}/compose?embedded=1",
            "card_href": f"/web/tasks/{task.id}",
            "prompt": (
                "Помоги завершить настройку этой задачи. "
                "Прочитай сохранённые поля через work_task_get и если чего-то не хватает, "
                "задай один конкретный вопрос (с вариантами ответа); когда цель ясна — обнови название и описание этой задачи."
            ),
        }
    )
