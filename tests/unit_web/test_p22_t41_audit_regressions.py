"""Audit coverage for untrusted pause content and legacy schedule form values."""

import pytest
from starlette.datastructures import FormData

from tests.unit_web.test_p22_t40_task_ux_and_today_connections import _common_ctx, _templates
from tests.unit_web.test_p22_t41_task_edit_ux import _detail_ctx

__source_only__ = True


@pytest.mark.parametrize("embedded", [False, True])
def test_pause_content_and_author_are_escaped(embedded):
    ctx = {**_detail_ctx(paused=True), **_common_ctx()}
    ctx["embedded_editor"] = embedded
    payload = '<img src=x onerror="alert(1)">'
    ctx["task"]["pause_comment"] = payload
    ctx["task"]["paused_by_username"] = payload
    env = _templates()
    html = env.get_template("web/task_hub_detail.html").render(**ctx)
    assert payload not in html
    assert "&lt;img src=x" in html


@pytest.mark.parametrize(
    ("form", "expected"),
    [
        ({"cron_expr": "@once"}, {"type": "once"}),
        (
            {"cron_expr": "15 9 * * 1-5", "schedule_timezone": "Europe/Moscow"},
            {"type": "schedule", "cron": "15 9 * * 1-5", "timezone": "Europe/Moscow"},
        ),
        (
            {"schedule_type": "cron", "cron_expr": "0 12 * * *", "schedule_timezone": "UTC"},
            {"type": "schedule", "cron": "0 12 * * *", "timezone": "UTC"},
        ),
        ({"schedule_type": "once", "cron_expr": "0 12 * * *"}, {"type": "once"}),
    ],
)
def test_legacy_schedule_form_roundtrip(form, expected):
    from app.web.task_editor import editor_trigger

    assert editor_trigger(FormData(form)) == expected


@pytest.mark.parametrize("raw", ["garbage", "-1", "0"])
def test_invalid_collaborator_is_rejected_instead_of_silently_removed(raw):
    from app.web.task_surface import _parse_collaborator_ids

    # Malformed submitted membership must not silently become an empty desired set,
    # which would remove all existing collaborators when the form is saved.
    with pytest.raises(ValueError):
        _parse_collaborator_ids(FormData([("collaborator_ids", raw)]))
