"""Validate historical fixture inputs without adding write commands to the application."""

from typing import Any

from app.jobs.source_activity import SOURCE_JOB_TYPES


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
        return job_type in SOURCE_JOB_TYPES
