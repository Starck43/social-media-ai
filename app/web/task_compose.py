"""Reversible human/agent editing over the same canonical task services."""

from sqlalchemy import select
from starlette.responses import JSONResponse, RedirectResponse

from app.core.database import async_session_maker
from app.models.planner import Task, TaskParticipant
from app.services.planner.canonical_tasks import UpdateTask, task_service
from app.services.planner.contracts import TaskReschedule
from app.services.planner.tasks import PlannerConflict
from app.services.task_editor_drafts import read_draft, save_draft, seed_assist_welcome
from app.types import ActionType


async def compose_get(request, task_id):
    from app.web.task_editor import load_editor_task
    from app.web.task_surface import _render_create

    async with async_session_maker() as session:
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        row = await task_service._task(session, task_id, identity)
        if row.owner_user_id != identity[1] or row.status in {"done", "cancelled"}:
            raise PermissionError("task_update_denied")
        task = await task_service.get(task_id, session=session)
        participants = list(
            await session.scalars(
                select(TaskParticipant).where(
                    TaskParticipant.tenant_id == identity[0],
                    TaskParticipant.task_id == task_id,
                    TaskParticipant.role == "collaborator",
                )
            )
        )
    draft = await read_draft(task_id)
    try:
        _, plan_values = await load_editor_task(task_id)
    except ValueError:
        # Never replace an unsupported agent plan from a simplified form.
        plan_values = {"plan_readonly": "yes"}
    values = {**plan_values, **draft}
    from app.services.workspace.task_hub import _deadline_fields

    values["collaborator_ids"] = [str(part.user_id) for part in participants]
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
    step = (getattr(request, "query_params", {}) or {}).get("step") or "main"
    return await _render_create(request, None, None, "cloud", None, task=task, form=values, compose=True, step=step)


async def _apply_task_updates(session, task_id, task, version, form, timezone_name, hub):
    from app.web.task_surface import _deadline, _parse_collaborator_ids, _parse_grants

    has_human_fields = "title" in form
    if has_human_fields:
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
    collaborator_ids = _parse_collaborator_ids(form)
    if "collaborators_present" in form or "collaborator_ids" in form:
        version = await hub.sync_collaborators(
            task_id,
            collaborator_ids,
            grants=_parse_grants(form, collaborator_ids),
            expected_version=task.version,
            session=session,
        )
        task = task.model_copy(update={"version": version})
    return task


async def save_existing(request, task_id):
    from app.services.workspace import task_hub as hub
    from app.tasks.cron import resolve_tz
    from app.web.task_editor import prepare_plan
    from app.web.task_surface import _form_checked, _task_redirect

    form = await request.form()
    _form_checked(
        request,
        form,
        repeated=(
            "disk_key",
            "source_ids",
            "source_types",
            "platforms",
            "collaborator_ids",
            "collection_content_types",
            "collection_engagement_types",
            "crm_connection_ids",
            "mail_connection_ids",
            "mail_grant_refs",
        ),
    )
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
    confirmation_token = (form.get("confirmation") or "").strip() if intent == "publish" else ""
    if intent == "publish" and confirmation_token:
        # Confirmation tokens sign `task.version`, so verify and publish the
        # plan before mutating human task fields.
        async with async_session_maker() as session, session.begin():
            task = await task_service.get(task_id, session=session)
            version = int(form.get("expected_version", ""))
            if version != task.version:
                raise PlannerConflict("task_stale")
            from app.web.task_editor import load_editor_task

            await load_editor_task(task_id, session=session)
            await prepare_plan(
                session, task, form, browser_session=getattr(request, "session", None), confirmation=confirmation_token
            )
        if "title" in form or "collaborators_present" in form or "collaborator_ids" in form:
            async with async_session_maker() as session, session.begin():
                task = await task_service.get(task_id, session=session)
                task = await _apply_task_updates(session, task_id, task, task.version, form, timezone_name, hub)
    else:
        async with async_session_maker() as session, session.begin():
            task = await task_service.get(task_id, session=session)
            version = int(form.get("expected_version", ""))
            if version != task.version:
                raise PlannerConflict("task_stale")
            if intent in {"preview", "publish"}:
                from app.web.task_editor import load_editor_task

                # Reject unsupported current plans before mutating any task fields.
                await load_editor_task(task_id, session=session)
            task = await _apply_task_updates(session, task_id, task, version, form, timezone_name, hub)
        if intent == "publish":
            async with async_session_maker() as session, session.begin():
                await prepare_plan(
                    session, task, form, browser_session=getattr(request, "session", None), direct_publish=True
                )
        elif intent == "preview":
            async with async_session_maker() as session, session.begin():
                preview = await prepare_plan(session, task, form, browser_session=getattr(request, "session", None))
    is_embedded = form.get("embedded") == "1" or (getattr(request, "query_params", {}) or {}).get("embedded") == "1"
    close_after_save = form.get("close_after_save") == "1"
    if intent in {"preview", "publish"}:
        if intent == "preview":
            from app.web.task_surface import _render_create

            return await _render_create(
                request, None, None, "cloud", None, task=task, form=form, compose=True, preview=preview, step="review"
            )
        return _task_redirect(
            task_id,
            embedded=is_embedded,
            edit=False,
            saved=True,
            close=close_after_save,
            setup_saved=True,
        )
    if intent == "delegate":
        return await delegate_response(
            task,
            form,
            is_fresh_assist=not has_substantive_task_input(form, title=task.title, description=task.description),
        )
    # Keep manual save available without granting or requiring AI access.
    if is_embedded:
        target = (
            f"/web/tasks/{task_id}?embedded=1&close=1"
            if close_after_save
            else f"/web/tasks/{task_id}?embedded=1&edit=1&saved=1#task-editor-summary"
        )
        return RedirectResponse(target, status_code=303)
    return RedirectResponse(f"/web/tasks/{task_id}", status_code=303)


PLACEHOLDER_ASSIST_TITLES = ("Новая задача — уточнить с агентом", "Новая задача")


def has_substantive_task_input(form, *, title: str | None = None, description: str | None = None) -> bool:
    """Return True only when title, description, or execution settings carry real intent (ignoring metadata defaults)."""
    raw_title = (form.get("title", "") if title is None else title) or ""
    clean_title = raw_title.strip()
    if clean_title and clean_title not in PLACEHOLDER_ASSIST_TITLES:
        return True
    raw_desc = (form.get("description", "") if description is None else description) or ""
    if raw_desc.strip():
        return True
    has_sources = bool(form.getlist("source_ids")) if hasattr(form, "getlist") else bool(form.get("source_ids"))
    return bool((form.get("queries") or "").strip() or (form.get("scenario_id") or "").strip() or has_sources)


async def _workspace_assist_experience(current_task_id: int) -> dict[str, list[str]]:
    """Gather already-authorized workspace tasks, sources, and scenarios to anchor creation."""
    recent_tasks: list[str] = []
    sources: list[str] = []
    scenarios: list[str] = []
    try:
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.VIEW)
            rows = list(
                (
                    await session.scalars(
                        select(Task)
                        .where(
                            Task.tenant_id == identity[0],
                            Task.id != current_task_id,
                            task_service.visibility(identity[1], identity[2]),
                        )
                        .order_by(Task.id.desc())
                        .limit(8)
                    )
                ).all()
            )
            projected = await task_service.project_for_actor(rows, session, identity) if rows else []
            for row in projected:
                title = (row.title or "").strip()
                if title and not title.startswith("Новая задача — уточнить"):
                    recent_tasks.append(title)
                if len(recent_tasks) >= 3:
                    break
    except Exception:
        pass
    try:
        from app.web.task_editor import editor_options

        opts = await editor_options()
        for src in (opts.get("sources") or [])[:4]:
            label = str(src.get("label") or src.get("name") or "").strip()
            if label:
                sources.append(label)
        for _sid, sname in (opts.get("scenarios") or [])[:4]:
            name = str(sname or "").strip()
            if name:
                scenarios.append(name)
    except Exception:
        pass
    return {"recent_tasks": recent_tasks[:3], "sources": sources[:3], "scenarios": scenarios[:3]}


def _build_assist_welcome(experience: dict[str, list[str]]) -> str:
    """Format an opening assistant message grounded in workspace experience with guiding questions."""
    recent_tasks = experience.get("recent_tasks") or []
    sources = experience.get("sources") or []
    scenarios = experience.get("scenarios") or []

    lines = ["Давайте соберём новую задачу с нуля."]
    exp_parts: list[str] = []
    if scenarios:
        exp_parts.append("сценарии: " + ", ".join(s[:40] for s in scenarios))
    if sources:
        exp_parts.append("источники: " + ", ".join(s[:40] for s in sources))
    if recent_tasks:
        exp_parts.append("прошлые задачи: " + "; ".join(t[:48] for t in recent_tasks))
    if exp_parts:
        lines.append("Из вашего опыта в этом пространстве уже доступны " + "; ".join(exp_parts) + ".")
    else:
        lines.append(
            "Здесь пока нет готовых сценариев и подключённых источников, поэтому начнём с самой цели и выберем удобный формат."
        )

    lines.extend(
        [
            "",
            "Ответьте на 1–3 коротких вопроса, чтобы принять решение:",
            "1. **Цель и формат:** нужно разовое поручение/напоминание, регулярный мониторинг публикаций или разбор переписки?",
            "2. **Опора и данные:** взять за основу прошлую задачу/подключённый источник или задать новые условия?",
            "3. **Результат и срок:** что должно получиться на выходе и как часто проверять?",
        ]
    )

    options: list[str] = []
    if recent_tasks:
        options.append(f"Взять за основу: {recent_tasks[0][:38]}")
    if sources:
        options.append(f"По источнику: {sources[0][:42]}")
    if scenarios:
        options.append(f"По сценарию: {scenarios[0][:42]}")
    for fallback in (
        "Разовая задача или напоминание",
        "Регулярный мониторинг по теме",
        "Разбор переписки с клиентами",
    ):
        if len(options) < 4 and fallback not in options:
            options.append(fallback)
    lines.append("")
    lines.append("[[options: " + " | ".join(options[:4]) + "]]")
    return "\n".join(lines)


async def delegate_response(task, form, *, is_fresh_assist: bool = False):
    raw_error = (form.get("last_error", "") if hasattr(form, "get") else "").strip()
    if not raw_error:
        try:
            existing_draft = await read_draft(task.id)
            raw_error = str((existing_draft or {}).get("last_error") or "").strip()
        except Exception:
            raw_error = ""
    try:
        draft_kwargs: dict = {"fresh_assist": is_fresh_assist}
        if raw_error:
            draft_kwargs["last_error"] = raw_error
        await save_draft(task.id, task.version, form, **draft_kwargs)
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
    if is_fresh_assist:
        welcome = _build_assist_welcome(await _workspace_assist_experience(task.id))
        await seed_assist_welcome(task.id, welcome)
    raw_title = (getattr(task, "title", "") or "").strip()
    raw_desc = (getattr(task, "description", "") or "").strip()
    if raw_title and raw_title not in PLACEHOLDER_ASSIST_TITLES:
        substantive_prompt = f"Помоги проработать и настроить задачу «{raw_title[:200]}»."
        if raw_desc:
            substantive_prompt += f" Описание: {raw_desc[:400]}"
    elif raw_desc:
        substantive_prompt = f"Помоги оформить и настроить задачу по описанию: {raw_desc[:400]}"
    else:
        substantive_prompt = "Помоги завершить настройку этой задачи на основе сохранённого черновика."
    if raw_error:
        substantive_prompt += (
            f" При попытке сохранения возникла ошибка: {raw_error[:300]}. Объясни причину и помоги исправить настройки."
        )

    return JSONResponse(
        {
            "task_id": task.id,
            "version": task.version,
            "chat_href": f"/web/chat?conversation=task:{task.id}&embedded=1",
            "manual_href": f"/web/tasks/{task.id}/compose?embedded=1",
            "card_href": f"/web/tasks/{task.id}",
            "is_fresh_assist": is_fresh_assist,
            "prompt": "" if is_fresh_assist else substantive_prompt,
        }
    )
