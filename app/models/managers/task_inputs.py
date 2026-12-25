"""Task input validation/projection helpers, independent of persistence ownership."""

from typing import Any

# Workspace-level jobs do not need concrete source links or content date bounds.
SOURCE_BASED_JOB_TYPES = frozenset({"collect", "analyze"})


def has_discovery_inputs(collection: Any) -> bool:
    """Older plans kept search queries directly on the collection."""
    if not isinstance(collection, dict):
        return False
    discovery = collection.get("discovery")
    return bool(
        collection.get("queries")
        or (
            isinstance(discovery, dict)
            and discovery.get("queries")
            and (discovery.get("communities") or discovery.get("people"))
        )
    )


class TaskInputsMixin:
    """Validate saved schedules and read task inputs for execution."""

    @staticmethod
    def _validate_job_retention_schedule(job_type: str | None, payload: Any, cron_expr: str | None) -> None:
        if (
            job_type == "prune"
            and isinstance(payload, dict)
            and payload.get("mode") == "job_history"
            and cron_expr == "@once"
        ):
            raise ValueError("Настройка хранения истории должна быть повторяемой, например ежедневно.")

    @staticmethod
    def _validate_task_plan_binding(job_type: str | None, payload: Any, cron_expr: str | None, scenario_id: int | None):
        """Keep typed plan, persisted scenario and scheduler trigger aligned."""
        from app.services.task_plans import TaskPlanError, apply_parsed_task_plan, read_saved_task_plan

        try:
            plan = read_saved_task_plan(payload)
        except TaskPlanError as error:
            raise ValueError(str(error)) from error
        if plan is None:
            return
        if job_type not in {"collect", "analyze"}:
            raise ValueError("A social task plan requires a collect or analyze task")
        if plan.trigger.type == "schedule" and cron_expr != plan.trigger.cron:
            raise ValueError("Task schedule and task plan schedule must match")
        if plan.trigger.type == "once" and cron_expr != "@once":
            raise ValueError("A one-off task plan requires an @once task")
        if scenario_id != plan.scenario_id:
            raise ValueError("Task plan scenario must match the persisted task scenario")
        canonical = apply_parsed_task_plan({}, plan, job_type=job_type)
        for key in ("collection", "cli_dates"):
            if payload.get(key) != canonical.get(key):
                raise ValueError(f"Task plan and {key} must be stored together in canonical form")

    @staticmethod
    def requires_sources(job_type: str) -> bool:
        """Whether a task of this job type needs at least one active source."""
        return job_type in SOURCE_BASED_JOB_TYPES

    @staticmethod
    def wants_deactivate_after_success(payload: Any) -> bool:
        """Whether this task is a trial: stop after its first successful run.

        The owner decides this when the task is created. A recurring schedule
        that was never confirmed as one-off is a normal task and keeps running;
        only an explicit `deactivate_after_success` in the payload ends it.
        """
        return isinstance(payload, dict) and payload.get("deactivate_after_success") is True
