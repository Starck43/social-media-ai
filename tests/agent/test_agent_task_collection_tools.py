"""Chat task tools expose the same task-owned collection intent.

The chat route matters for parity: a block created there must not be a different
shape, and the confirmation must let the owner judge what will be collected
before approving the write.
"""

from __future__ import annotations

from app.agent import runtime


def test_task_add_confirmation_summarises_the_collection() -> None:
    preview = runtime._human_confirmation(
        "task_add",
        {
            "name": "Мониторинг",
            "job_type": "analyze",
            "cron": "0 9 * * *",
            "start_date": "2026-10-01",
            "collection": {
                "content_types": ["posts", "comments"],
                "limit": 250,
                "queries": ["доставка"],
                "city": {"name": "Киров"},
            },
        },
    )
    assert "сбор:" in preview
    assert "записи + комментарии" in preview
    assert "лимит 250" in preview
    assert "город Киров" in preview
    assert "доставка" in preview


def test_task_update_confirmation_names_the_collection_change() -> None:
    preview = runtime._human_confirmation("task_update", {"name": "Мониторинг", "collection": {"limit": 10}})
    assert "сбор" in preview
