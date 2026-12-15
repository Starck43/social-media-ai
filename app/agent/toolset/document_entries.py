"""Contextual agent tools for Documents, Files and Knowledge task entry points (P22-T92)."""

from __future__ import annotations

from typing import Any

from app.agent.tools import tool

_INPUT_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {
            "type": "string",
            "enum": ["document_version", "knowledge_snippet", "file_catalog_object"],
        },
        "resource_id": {"type": "integer", "minimum": 1},
        "revision_id": {"type": "integer", "minimum": 1},
        "connection_id": {"type": "integer", "minimum": 1},
        "format": {"type": "string", "enum": ["markdown", "text", "metadata_only"]},
        "expected_hash": {"type": "string"},
    },
    "required": ["kind", "resource_id"],
}


@tool(
    name="documents_entry_sources",
    description=(
        "Показать доступные текущему пользователю версии документов, фрагменты базы знаний, "
        "метаданные подключённых файлов (только при включённом флаге и в границе cloud) и честный "
        "статус недоступных типов источников."
    ),
    parameters={
        "type": "object",
        "properties": {
            "boundary": {"type": "string", "enum": ["local_only", "company", "cloud"]},
            "query": {"type": "string"},
        },
    },
    required_permission="collection.source.view",
)
async def documents_entry_sources(boundary: str = "cloud", query: str = "") -> dict[str, Any]:
    from app.services.knowledge.task_entry import list_entry_sources

    try:
        result = await list_entry_sources(boundary=boundary, query=query)
        return result.model_dump()
    except PermissionError:
        return {"code": "permission_denied", "error": "Недостаточно прав для просмотра источников."}
    except ValueError:
        return {"code": "invalid_request", "error": "Некорректные параметры запроса источников."}


@tool(
    name="documents_entry_run",
    description=(
        "Выполнить базовую операцию (convert_to_text, merge_drafts, compare_drafts, cite_metadata) "
        "над выбранными авторизованными версиями документов, фрагментами знаний или метаданными файла. "
        "При create_task=true создаёт каноническую задачу с сохранением цитат и привязки к ресурсам; "
        "исходные записи и файлы не изменяются."
    ),
    parameters={
        "type": "object",
        "properties": {
            "operation": {
                "type": "string",
                "enum": ["convert_to_text", "merge_drafts", "compare_drafts", "cite_metadata"],
            },
            "boundary": {"type": "string", "enum": ["local_only", "company", "cloud"]},
            "inputs": {"type": "array", "items": _INPUT_ITEM_SCHEMA},
            "granularity": {"type": "string", "enum": ["line", "word"]},
            "create_task": {"type": "boolean"},
            "task_title": {"type": "string"},
            "visibility": {"type": "string", "enum": ["private", "shared", "workspace"]},
        },
        "required": ["operation", "inputs"],
    },
    required_permission="collection.source.view",
)
async def documents_entry_run(
    operation: str,
    inputs: list[dict[str, Any]],
    boundary: str = "cloud",
    granularity: str = "line",
    create_task: bool = False,
    task_title: str | None = None,
    visibility: str = "private",
) -> dict[str, Any]:
    from app.services.knowledge.documents import DocumentConflict, DocumentUnavailable
    from app.services.knowledge.task_entry import run_entry_operation

    payload: dict[str, Any] = {
        "operation": operation,
        "boundary": boundary,
        "inputs": inputs,
        "granularity": granularity,
        "create_task": create_task,
        "visibility": visibility,
    }
    if task_title is not None:
        payload["task_title"] = task_title
    try:
        result = await run_entry_operation(payload)
        return result.model_dump()
    except PermissionError:
        return {"code": "permission_denied", "error": "Недостаточно прав для выбранной операции или создания задачи."}
    except DocumentUnavailable:
        return {"code": "resource_unavailable", "error": "Один или несколько источников недоступны или отозваны."}
    except DocumentConflict:
        return {"code": "document_conflict", "error": "Содержимое источника изменилось; обновите выбор."}
    except ValueError:
        return {
            "code": "invalid_request",
            "error": "Неподдерживаемый формат, операция или набор источников (HTML и байты файлов не поддерживаются).",
        }


@tool(
    name="documents_entry_task_result",
    description=(
        "Прочитать результат канонической задачи документов/знаний/файлов с повторной проверкой прав "
        "на все привязанные источники в текущем рабочем пространстве."
    ),
    parameters={
        "type": "object",
        "properties": {
            "task_id": {"type": "integer", "minimum": 1},
            "boundary": {"type": "string", "enum": ["local_only", "company", "cloud"]},
        },
        "required": ["task_id"],
    },
    required_permission="planner.task.view",
)
async def documents_entry_task_result(task_id: int, boundary: str = "cloud") -> dict[str, Any]:
    from app.services.knowledge.documents import DocumentUnavailable
    from app.services.knowledge.task_entry import read_entry_task_result

    try:
        result = await read_entry_task_result(task_id, boundary=boundary)
        return result.model_dump()
    except PermissionError:
        return {"code": "permission_denied", "error": "Недостаточно прав для просмотра результата задачи."}
    except DocumentUnavailable:
        return {"code": "entry_task_unavailable", "error": "Задача документов/знаний недоступна."}
    except ValueError:
        return {"code": "invalid_request", "error": "Некорректная граница данных."}
