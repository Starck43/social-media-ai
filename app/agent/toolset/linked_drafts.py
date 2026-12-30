"""Review and create a connected set of private, inert task drafts in chat."""

from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.toolset.work_tasks import _ADVICE_MAX_STEPS, _proposal_graph
from app.core.database import async_session_maker
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.dependencies import DependencyChange, DependencyEdit, dependency_service
from app.types import ActionType

# Only unbound requirements. Artifact pins, run IDs and decisions are never model inputs.
RESULT_KINDS = {
    "success": "завершение",
    "collected": "сбор данных",
    "analysis": "анализ",
    "digest": "сводка",
    "accepted": "одобрение",
    "rejected": "отказ",
}
DRAFT_STEP = {
    "type": "object",
    "properties": {
        "key": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,31}$"},
        "title": {"type": "string"},
        "output": {"type": "string"},
        "result_kind": {
            "type": "string",
            "enum": list(RESULT_KINDS),
            "description": "Какой результат этого шага нужен следующим шагам. По умолчанию success.",
        },
        "reuse_task_id": {"type": "integer", "minimum": 1, "maximum": 2**31 - 1},
        "depends_on": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["key", "title", "output"],
    "additionalProperties": False,
}


def _validate(steps):
    if not 2 <= len(steps) <= _ADVICE_MAX_STEPS or not _proposal_graph(steps)["valid"]:
        raise ValueError("invalid_draft_graph")
    neighbors = {step["key"]: set() for step in steps}
    reused = set()
    for step in steps:
        key = step["key"]
        parents = step.get("depends_on", [])
        if len(parents) != len(set(parents)):
            raise ValueError("duplicate_draft_link")
        if "reuse_task_id" in step:
            task_id = step["reuse_task_id"]
            if parents or task_id in reused:
                raise ValueError("existing_card_must_be_a_unique_root")
            reused.add(task_id)
        for parent in parents:
            neighbors[key].add(parent)
            neighbors[parent].add(key)
    # A separate component could sneak unrelated work into a card conversation.
    seen = set()
    todo = [steps[0]["key"]]
    while todo:
        key = todo.pop()
        if key not in seen:
            seen.add(key)
            todo.extend(neighbors[key] - seen)
    if len(seen) != len(steps):
        raise ValueError("unrelated_draft")


async def _actor(db):
    actor = await task_service.action_actor(db, ActionType.CREATE)
    if not all(task_service.action_allowed(actor, action) for action in (ActionType.VIEW, ActionType.UPDATE)):
        raise PermissionError("linked_drafts_denied")
    return actor


async def prepare_linked_drafts(steps: list[dict], *, session: AsyncSession | None = None) -> dict:
    """The tool contract has already copied and type-checked the public arguments."""
    if session is None:
        async with async_session_maker() as db, db.begin():
            return await prepare_linked_drafts(steps, session=db)
    _validate(steps)
    versions = {}
    actor = await _actor(session)
    for step in steps:
        if "reuse_task_id" in step:
            row = await task_service._task(session, step["reuse_task_id"], actor, lock=True)
            versions[step["key"]] = row.version
            step["title"] = row.title_encrypted
        for field in ("title", "output"):
            text = " ".join(step[field].split())
            if not text or len(text) > 500 or "\x00" in text:
                raise ValueError("invalid_draft_text")
            step[field] = text
    return {"steps": steps, "review": {"versions": versions, "code": uuid4().hex[:12]}}


def _literal(text: str) -> str:
    # Keep untrusted titles and proposed results literal in the Markdown transcript.
    fence = "`"
    while fence in text:
        fence += "`"
    return f"{fence} {text} {fence}"


def draft_review(steps: list[dict], review: dict) -> str:
    positions = {step["key"]: i for i, step in enumerate(steps, 1)}
    lines = [
        "Связанные задачи. Новые черновики будут личными, без запуска, расписания и публикации. Доступ не меняется."
    ]
    for step in steps:
        label = f"Использовать №{step['reuse_task_id']} без изменений" if "reuse_task_id" in step else "Новый черновик"
        result = RESULT_KINDS[step.get("result_kind", "success")]
        line = f"{positions[step['key']]}. {label} — {_literal(step['title'])}. Результат ({result}) — {_literal(step['output'])}."
        if parents := step.get("depends_on"):
            line += " Нужны результаты шагов " + ", ".join(str(positions[key]) for key in parents) + "."
        lines.append(line)
    lines.append("Можно изменить или пересобрать предложение, подтвердить его кнопкой или отменить.")
    lines.append(f"Требуется подтверждение: создать черновики №{review['code']}.")
    return "\n".join(lines)


async def task_plan_drafts(steps: list[dict[str, Any]], review: dict[str, Any] | None = None) -> dict:
    """Only the runtime can issue and consume the exact approved review."""
    _validate(steps)
    if not review or set(review["versions"]) != {s["key"] for s in steps if "reuse_task_id" in s}:
        raise ValueError("missing_draft_review")
    ids = {}
    versions = {}
    created = []
    async with async_session_maker() as db, db.begin():
        await _actor(db)
        for step in steps:
            key = step["key"]
            if "reuse_task_id" in step:
                ids[key] = step["reuse_task_id"]
                versions[ids[key]] = review["versions"][key]
            else:
                draft = await task_service.create(
                    CreateTask(title=step["title"], description=step["output"]), session=db
                )
                ids[key] = draft.id
                versions[draft.id] = draft.version
                created.append(draft.id)
        kinds = {step["key"]: step.get("result_kind", "success") for step in steps}
        changes = [
            DependencyChange(
                operation="add", predecessor_id=ids[parent], successor_id=ids[step["key"]], requires=kinds[parent]
            )
            for step in steps
            for parent in step.get("depends_on", [])
        ]
        # T05 locks every endpoint, checks fresh rights/versions and the full graph.
        # Any failure must escape the transaction, including a stale final edge.
        await dependency_service.apply(DependencyEdit(expected_versions=versions, changes=changes), session=db)
    return {"created": created, "links": len(changes)}
