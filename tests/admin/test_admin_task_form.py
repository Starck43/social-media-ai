"""Admin source and collected-item view contracts."""

from __future__ import annotations

from types import SimpleNamespace


def test_source_admin_marks_the_task_owned_search_lane() -> None:
    from app.admin.views import SourceAdmin

    assert SourceAdmin.column_labels["owner_task_id"] == "Поиск задачи (lane)"
    assert "owner_task_id" not in SourceAdmin.form_columns, "the task creates its own lane"
    formatter = SourceAdmin.column_formatters_detail["owner_task_id"]
    assert formatter(SimpleNamespace(owner_task_id=None), None) == "—"
    assert formatter(SimpleNamespace(owner_task_id=17), None) == "17"
    assert "SEARCH" in SourceAdmin.form_args["source_type"]["description"]


def test_collected_item_admin_exposes_selection_and_lane_fields() -> None:
    from app.admin.views import CollectedItemAdmin

    assert {"content_type", "selection_status"} <= set(CollectedItemAdmin.column_list)
    assert {"lane_id", "selection_status", "selection_reason"} <= set(CollectedItemAdmin.form_excluded_columns)
    for field in ("content_type", "parent_external_id", "lane_id", "selection_status", "selection_reason"):
        assert field in CollectedItemAdmin.column_labels, field
    assert "Родительская запись" in CollectedItemAdmin.form_args["parent_external_id"]["label"]
