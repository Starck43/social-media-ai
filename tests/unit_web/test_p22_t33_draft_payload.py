"""A draft marker with a non-object payload must stay inert (P22-T33)."""

from __future__ import annotations

import pytest

from app.services.task_editor_drafts import MARKER, draft_payload
from app.web.chat import _editor_draft_display

__source_only__ = True

FALLBACK = "Переданы настройки задачи. Актуальные данные доступны в карточке."


@pytest.mark.parametrize("raw", ("[]", "null", '"x"', "123", "true"))
def test_non_object_draft_payload_does_not_break_chat_rendering(raw):
    content = MARKER + raw

    assert _editor_draft_display(content) == FALLBACK
    with pytest.raises(TypeError):
        draft_payload(content)


def test_object_draft_payload_keeps_the_visible_summary():
    content = MARKER + '{"plan_revision": 0, "task": {"title": "Call"}, "fields": {"queries": ["a"]}}'

    assert draft_payload(content)["fields"] == {"queries": ["a"]}
    displayed = _editor_draft_display(content)
    assert "Задача: Call" in displayed and "Фразы: a" in displayed
