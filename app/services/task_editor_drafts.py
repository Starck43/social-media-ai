"""Private editor handoffs stored in the existing task conversation transcript.

The Task remains authoritative for shared fields; these snapshots contain only
unfinished automation input. They confer neither connector access nor run consent.
"""

import json
from collections.abc import Mapping

from sqlalchemy import func, select

from app.core.database import async_session_maker
from app.core.permissions import get_current_user
from app.core.tenant_context import current_tenant_id
from app.models import AgentMessage, TaskChatBinding, TaskPlanRevision
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerConflict
from app.services.task_chat import OPEN_STATUSES, task_chat_service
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


FIELDS = frozenset(
    """
    source_types task_type platform platforms source_ids queries queries_match city city_id
    window_type rolling_days start_date end_date scenario_name scenario_prompt scenario_id
    collection_details_present collection_content_types collection_engagement_types
    web_mode web_query web_urls web_max_results web_fetch_top_n web_max_bytes
    web_timeout_seconds web_save_evidence web_data_boundary web_scenario_id web_target_brands web_target_competitors web_target_hashtags web_target_influencer_names web_target_keywords_list web_target_topic_list web_result_hint
    crm_connection_ids crm_scenario_id crm_entity_kind crm_dedup_key crm_destination crm_dry_run crm_dry_run_present
    crm_max_items crm_watermark crm_deal_files crm_select
    disk_key disk_limit disk_draft
    mail_connection_ids mail_scenario_id mail_select
    schedule_type schedule_time schedule_cron cron_expr schedule_timezone digest_period usernames last_error
    """.split()
)


def _draft_value(value):
    """One form value from a browser form or the agent's JSON arguments.

    A form sends strings; the model sends the same values as JSON, where a
    scenario id or a day count is a number. Both describe one draft, so a
    scalar is coerced to its form text instead of rejecting the whole request.
    Booleans follow the controls in the editor form, which submit `yes`/`no`
    (the checkbox is simply absent when off). Containers and other objects stay
    invalid.
    """
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value)
    return value


def clean_fields(form):
    if not isinstance(form, Mapping):
        raise ValueError("invalid_editor_draft")
    raw_fields = {key: form[key] for key in sorted(FIELDS) if key in form}
    if hasattr(form, "getlist"):
        # An editor draft overlays the published revision. Omitted checkboxes
        # must clear old selections when an explicit selector was submitted.
        crm = form.get("task_type") == "crm" and "crm_select" in form
        mail = form.get("task_type") == "mail" and "mail_select" in form
        if crm:
            raw_fields["crm_deal_files"] = form.get("crm_deal_files", "no")
        if crm or "crm_connection_ids" in form:
            raw_fields["crm_connection_ids"] = form.getlist("crm_connection_ids")
        if mail or "mail_connection_ids" in form:
            raw_fields["mail_connection_ids"] = form.getlist("mail_connection_ids")
        if crm or "disk_key" in form:
            raw_fields["disk_key"] = form.getlist("disk_key")
        if "source_ids" in form:
            raw_fields["source_ids"] = form.getlist("source_ids")
        if "source_types" in form:
            raw_fields["source_types"] = form.getlist("source_types")
        if "platforms" in form:
            raw_fields["platforms"] = form.getlist("platforms")
        if "collection_content_types" in form:
            raw_fields["collection_content_types"] = form.getlist("collection_content_types")
        if "collection_engagement_types" in form:
            raw_fields["collection_engagement_types"] = form.getlist("collection_engagement_types")
    fields: dict[str, str | list[str]] = {}
    for key, value in raw_fields.items():
        if value is None:
            continue
        if isinstance(value, list):
            if len(value) > 100:
                raise ValueError("invalid_editor_draft")
            items = [_draft_value(item) for item in value]
            if any(not isinstance(item, str) for item in items):
                raise ValueError("invalid_editor_draft")
            fields[key] = items
            continue
        value = _draft_value(value)
        if not isinstance(value, str):
            raise ValueError("invalid_editor_draft")
        fields[key] = value
    raw = json.dumps(fields, ensure_ascii=False)
    if len(raw.encode()) > 24000:
        raise ValueError("invalid_editor_draft")
    # Payment consent is deliberately excluded. A draft can never restore it.
    return fields


def _actor_draft_messages(tenant_id, actor_id, task_ids):
    return (
        select(AgentMessage)
        .select_from(AgentMessage)
        .join(TaskChatBinding, TaskChatBinding.session_id == AgentMessage.session_id)
        .where(
            TaskChatBinding.tenant_id == tenant_id,
            TaskChatBinding.user_id == actor_id,
            TaskChatBinding.task_id.in_(task_ids),
            AgentMessage.tenant_id == tenant_id,
            AgentMessage.role == "user",
            AgentMessage.content.startswith(MARKER),
        )
    )


async def unconfigured_draft_ids(session, identity, task_ids):
    """Return presence only, for visible candidate IDs already established to have no plan."""
    if not task_ids:
        return set()
    latest = (
        _actor_draft_messages(identity[0], identity[1], task_ids)
        .with_only_columns(TaskChatBinding.task_id, func.max(AgentMessage.id).label("message_id"))
        .group_by(TaskChatBinding.task_id)
        .subquery()
    )
    rows = await session.execute(
        select(latest.c.task_id, AgentMessage.content).join(AgentMessage, AgentMessage.id == latest.c.message_id)
    )
    return {task_id for task_id, content in rows if _current_draft_fields(content, 0)}


async def setup_draft_affordances(session, identity, rows, *, planned_ids, editable_ids):
    """T125 projection for already visible rows in the current workspace and actor's scope.

    A stored revision, even without a scenario or accessible results, is not
    an unfinished setup. Only the live actor's own normalized draft matters.
    Return presence and the existing workspace chat gate, never draft fields.
    """
    if not editable_ids or not task_service.action_allowed(identity, ActionType.UPDATE):
        return set(), False
    candidates = [
        row.id
        for row in rows
        if row.id not in planned_ids
        and row.id in editable_ids
        and row.status in OPEN_STATUSES
        and row.recurrence_source == "planner"
    ]
    drafts = await unconfigured_draft_ids(session, identity, candidates)
    return drafts, bool(drafts) and await task_chat_service.ai_chat_available(session=session)


async def read_draft(task_id, *, session=None):
    if session is None:
        async with async_session_maker() as owned:
            return await read_draft(task_id, session=owned)
    await task_service.get(task_id, session=session)
    actor = get_current_user()
    row = await session.scalar(
        _actor_draft_messages(current_tenant_id(), actor.id, [task_id]).order_by(AgentMessage.id.desc()).limit(1)
    )
    if not row:
        return {}
    current_revision = await execution_revision(session, current_tenant_id(), task_id)
    return _current_draft_fields(row.content, current_revision)


def _current_draft_fields(content, current_revision):
    try:
        payload = draft_payload(content)
        if payload.get("plan_revision", 0) != (current_revision or 0):
            return {}
        fields = payload["fields"]
        if not isinstance(fields, dict):
            raise TypeError("invalid_editor_draft")
        return clean_fields(fields)
    except (ValueError, KeyError, TypeError):
        return {}


async def save_draft(task_id, expected_version, fields, *, fresh_assist: bool = False, last_error: str | None = None):
    if type(expected_version) is not int or expected_version <= 0:
        raise ValueError("invalid_editor_draft")
    fields = clean_fields(fields)
    if last_error is not None:
        cleaned_error = str(last_error).strip()[:500]
        if cleaned_error:
            fields["last_error"] = cleaned_error
        else:
            fields.pop("last_error", None)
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
        body = {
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
        }
        if fresh_assist:
            body["fresh_assist"] = True
        # The draft is the latest snapshot, not a log: the editor autosaves on
        # every change, so appending each copy would flood the conversation
        # transcript and the model history. Replace the newest row in place and
        # drop superseded copies from earlier autosaves.
        content = MARKER + json.dumps(body, ensure_ascii=False)
        drafts = list(
            (
                await session.scalars(
                    select(AgentMessage)
                    .where(
                        AgentMessage.tenant_id == identity[0],
                        AgentMessage.session_id == scope.session_id,
                        AgentMessage.role == "user",
                        AgentMessage.content.startswith(MARKER),
                    )
                    .order_by(AgentMessage.id.desc())
                )
            ).all()
        )
        if drafts:
            drafts[0].content = content
            for stale in drafts[1:]:
                await session.delete(stale)
        else:
            session.add(
                AgentMessage(
                    tenant_id=identity[0],
                    session_id=scope.session_id,
                    role="user",
                    content=content,
                )
            )
    return {"task_id": task_id, "task_version": expected_version, "fields": fields}


async def seed_assist_welcome(task_id: int, welcome_text: str) -> bool:
    """Seed one initial assistant greeting with questions on a brand-new assisted task."""
    body = (welcome_text or "").strip()
    if not body:
        return False
    scope = await task_chat_service.ensure_task_conversation(task_id)
    async with async_session_maker() as session, session.begin():
        identity = await task_service.action_actor(session, ActionType.UPDATE)
        task = await task_service._task(session, task_id, identity, lock=True)
        if not await task_service._can_edit(session, task, identity):
            raise PermissionError("task_update_denied")
        existing = list(
            (
                await session.scalars(
                    select(AgentMessage.content).where(
                        AgentMessage.tenant_id == identity[0],
                        AgentMessage.session_id == scope.session_id,
                        AgentMessage.role.in_(("user", "assistant")),
                    )
                )
            ).all()
        )
        has_dialogue = any(isinstance(text, str) and text.strip() and not text.startswith(MARKER) for text in existing)
        if has_dialogue:
            return False
        session.add(
            AgentMessage(
                tenant_id=identity[0],
                session_id=scope.session_id,
                role="assistant",
                content=body,
            )
        )
        return True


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
