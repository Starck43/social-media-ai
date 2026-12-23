"""Public integration seams for the split web task modules."""

from importlib.util import find_spec
from typing import get_type_hints

from app.models import AgentTask, Job
from app.web import task_create_routes, task_presenters, task_routes, task_shared, tasks
from tests.shared import legacy_web_launch


def test_moved_model_annotations_resolve_for_runtime_introspection():
    """Split modules keep the names needed by typing.get_type_hints."""
    assert get_type_hints(task_presenters._job_summary)["job"] is Job
    assert get_type_hints(task_presenters._cancel_info)["job"] is Job
    assert get_type_hints(legacy_web_launch.run_task_now)["task"] is AgentTask


def test_compatibility_facade_reexports_canonical_objects():
    assert tasks.router is task_routes.router
    assert tasks.router is task_create_routes.router
    assert tasks._job_summary is task_presenters._job_summary
    assert tasks.Job is Job


def test_mounted_web_surface_excludes_the_retired_form_parser():
    assert find_spec("app.web.task_forms") is None
    for module in (task_shared, tasks):
        for name in (
            "AgentTask",
            "AgentTaskManager",
            "_payload_from_form",
            "_edit_payload",
            "_check_task_sources",
            "apply_selection",
        ):
            assert not hasattr(module, name)
            assert name not in module.__all__


def test_task_router_has_stable_methods_paths_and_handler_order():
    expected = [
        ("POST", "/tasks", "retired_task_form"),
        ("GET", "/tasks/vk-connections", "web_vk_connections"),
        ("GET", "/tasks/vk-search-categories", "web_vk_search_categories"),
        ("GET", "/tasks/", "legacy_tasks_list"),
        ("GET", "/tasks/{task_id}/edit", "legacy_task_edit"),
        ("GET", "/tasks/legacy/agent/{task_id}", "legacy_agent_card"),
    ]
    actual = [
        (method, route.path, route.endpoint.__name__)
        for route in tasks.router.routes
        for method in sorted(route.methods or ())
    ]
    assert actual == expected
    assert len({endpoint for _, _, endpoint in expected}) == 6


def test_route_modules_register_into_the_facade_router_once():
    route_endpoints = [route.endpoint for route in tasks.router.routes]
    assert route_endpoints.count(task_create_routes.retired_task_form) == 1
    assert route_endpoints.count(task_routes.web_vk_connections) == 1
    assert route_endpoints.count(task_routes.web_vk_search_categories) == 1


def test_retired_writers_are_absent_from_production_imports():
    from app.api.v1.endpoints import tasks as v1
    from app.jobs import dispatcher

    assert find_spec("app.jobs.enqueue") is None
    assert not hasattr(dispatcher, "run_task_directly")

    assert not hasattr(tasks, "task_create")
    assert not hasattr(task_create_routes, "task_create")
    for name in (
        "create_task",
        "update_task",
        "delete_task",
        "pause_task",
        "run_task",
        "run_task_oneoff",
        "run_task_plan",
    ):
        assert not hasattr(v1, name)


def test_web_facade_excludes_retired_launch_helpers():
    for name in ("run_task_now", "queue_task_now"):
        assert not hasattr(tasks, name)
        assert name not in tasks.__all__


def test_retired_form_writes_and_activation_checks_are_absent():
    for module in (task_shared, tasks):
        for name in (
            "_replace_task_sources",
            "_activate_selected_sources",
            "_can_activate",
            "_unified_analysis_scenario_block",
            "_duplicate_name",
        ):
            assert not hasattr(module, name)
            assert name not in module.__all__
