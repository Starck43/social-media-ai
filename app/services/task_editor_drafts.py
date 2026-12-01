"""Private editor handoffs stored in the existing task conversation transcript.

The Task remains authoritative for shared fields; these snapshots contain only
unfinished automation input. They confer neither connector access nor run consent.
"""

import json

from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.permissions import get_current_user
from app.core.tenant_context import current_tenant_id
from app.models import AgentMessage, TaskChatBinding, TaskPlanRevision
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerConflict
from app.services.task_chat import task_chat_service
from app.types import ActionType

MARKER = "[task-editor-draft-v1]\n"


def draft_payload(content) -> dict:
    """Parse a stored draft body; only a JSON object is a valid draft payload."""
    if not isinstance(content, str) or not content.startswith(MARKER):
        raise ValueError("invalid_editor_draft")
    payload = json.loads(content[len(MARKER) :])
    if not isinstance(payload, dict):
        raise TypeError("invalid_editor_draft")
    return payload


FIELDS = frozenset("""
    search_everywhere task_type platform source_ids queries queries_match city city_id
    window_type rolling_days start_date end_date scenario_name scenario_prompt scenario_id
    schedule_type schedule_time schedule_cron schedule_timezone digest usernames
    """.split())


def clean_fields(form):
    fields = {key: form[key] for key in sorted(FIELDS) if key in form}
    if hasattr(form, "getlist"):
        fields["source_ids"] = form.getlist("source_ids")
    raw = json.dumps(fields, ensure_ascii=False)
    if len(raw.encode()) > 24000 or any(
        not isinstance(value, (str, list))
        or (isinstance(value, list) and (len(value) > 100 or any(not isinstance(x, str) for x in value)))
        for value in fields.values()
    ):
        raise ValueError("invalid_editor_draft")
    for key, value in list(fields.items()):
        if isinstance(value, list):
            fields[key] = [str(item) for item in value]
    # Payment consent is deliberately excluded. A draft can never restore it.
    return fields


async def read_draft(task_id, *, session=None):
    if session is None:
        async with async_session_maker() as owned:
            return await read_draft(task_id, session=owned)
    await task_service.get(task_id, session=session)
    actor = get_current_user()
    row = await session.scalar(
        select(AgentMessage)
        .join(TaskChatBinding, TaskChatBinding.session_id == AgentMessage.session_id)
        .where(
            TaskChatBinding.tenant_id == current_tenant_id(),
            TaskChatBinding.user_id == actor.id,
            TaskChatBinding.task_id == task_id,
            AgentMessage.tenant_id == current_tenant_id(),
            AgentMessage.role == "user",
            AgentMessage.content.startswith(MARKER),
        )
        .order_by(AgentMessage.id.desc())
        .limit(1)
    )
    if not row:
        return {}
    current_revision = await execution_revision(session, current_tenant_id(), task_id)
    try:
        payload = draft_payload(row.content)
        if payload.get("plan_revision", 0) != (current_revision or 0):
            return {}
        fields = payload["fields"]
        if not isinstance(fields, dict):
            raise TypeError("invalid_editor_draft")
        return clean_fields(fields)
    except (ValueError, KeyError, TypeError):
        return {}


async def save_draft(task_id, expected_version, fields):
    if type(expected_version) is not int or expected_version <= 0:
        raise ValueError("invalid_editor_draft")
    fields = clean_fields(fields)
    # Allocate only through the actor/workspace-scoped conversation service.
    scope = await task_chat_service.ensure_task_conversation(task_id)
    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        task = await task_service._task(session, task_id, identity, lock=True)
        if not await task_service._can_edit(session, task, identity):
            raise PermissionError("task_update_denied")
        if task.version != expected_version:
            raise PlannerConflict("task_stale")
        revision = await execution_revision(session, identity[0], task_id)
        # Append through the ORM within the Task lock; no unversioned Task write.
        session.add(
            AgentMessage(
                tenant_id=identity[0],
                session_id=scope.session_id,
                role="user",
                content=MARKER
                + json.dumps(
                    {
                        "task_id": task_id,
                        "plan_revision": revision,
                        "fields": fields,
                        "task": task_service.project(task).model_dump(
                            mode="json",
                            include={
                                "title",
                                "description",
                                "priority",
                                "due_at",
                                "due_date",
                                "assignee_id",
                                "visibility",
                            },
                        ),
                    },
                    ensure_ascii=False,
                ),
            )
        )
    return {"task_id": task_id, "task_version": expected_version, "fields": fields}


async def execution_revision(session, tenant_id, task_id):
    return (
        await session.scalar(
            select(TaskPlanRevision.revision)
            .where(
                TaskPlanRevision.tenant_id == tenant_id,
                TaskPlanRevision.task_id == task_id,
            )
            .order_by(TaskPlanRevision.revision.desc())
            .limit(1)
        )
        or 0
    )
