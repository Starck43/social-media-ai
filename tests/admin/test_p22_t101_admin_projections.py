"""Registered SQLAdmin projections for the post-contraction task surfaces."""

from fastapi import FastAPI

__source_only__ = True


def test_registered_job_and_source_views_hide_sealed_legacy_references():
    from app.admin.setup import setup_admin

    admin = setup_admin(FastAPI())
    job = admin._find_model_view("job")
    source = admin._find_model_view("source")

    assert job._list_prop_names.count("task_run_id") == job._details_prop_names.count("task_run_id") == 1
    assert job._column_labels["task_run_id"] == "Запуск задачи"
    assert "agent_task_id" not in job._list_prop_names and "agent_task_id" not in job._details_prop_names
    assert "owner_task_id" not in source._list_prop_names and "owner_task_id" not in source._details_prop_names
    assert "owner_task_id" not in source.form_args["source_type"]["description"]
