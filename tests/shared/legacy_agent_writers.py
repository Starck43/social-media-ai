"""Historical comparisons for the unregistered task commands. Never register these handlers."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from app.services.planner.legacy_migration import LegacyExecutionTransferred
from app.services.task_contracts import agent_task_url
from tests.shared.legacy_task_contracts import TaskLaunchArguments, task_launch_tool_error


def _get_job_types() -> tuple[str, ...]:
    from app.jobs.handlers import HANDLERS

    return tuple(HANDLERS.keys())


# What `task_add` must carry.
#
# These used to be only described in the schema, so a model that sent `name`
# and a schedule got a task whose `job_type` was empty (scheduled, never
# readable) or whose `start_date` was missing (first run drained the whole
# history). A missing required field is now refused at the boundary, together
# with what is missing, so the same turn can ask the owner instead of creating
# a half-configured task.
_REQUIRED_START_DATE = ("start_date", "с какой даты собирать контент")
_MAX_PG_INTEGER = 2_147_483_647


def _transferred_schedule(error: LegacyExecutionTransferred) -> dict[str, str]:
    return {
        "code": "execution_transferred",
        "error": "Расписание перенесено. Откройте карточку и подтвердите новое действие.",
        "task_url": agent_task_url(error.schedule_id),
    }


def _missing_task_fields(
    *,
    cron: str,
    job_type: str,
    start_date: str | None,
) -> list[str]:
    """Names of the fields this task must carry but does not."""
    from app.utils.date_parsing import parse_date
    from tests.shared.legacy_schedules import LegacySchedules

    missing: list[str] = []
    if not str(job_type or "").strip():
        missing.append("job_type (что запускать)")
    if not str(cron or "").strip():
        missing.append("cron (расписание)")
    if job_type and LegacySchedules.requires_sources(job_type) and not parse_date(start_date):
        missing.append(_REQUIRED_START_DATE[0] + " (YYYY-MM-DD — " + _REQUIRED_START_DATE[1] + ")")
    return missing


async def task_add(
    name: str,
    cron: str,
    job_type: str,
    source_ids: list[int] | None = None,
    tracked_users: list[str] | None = None,
    keywords_list: list[str] | None = None,
    keywords_match: str | None = None,
    scenario_id: int | None = None,
    period: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    force_refresh: bool = False,
    force_reanalyze: bool = False,
    deactivate_after_success: bool = False,
    brands: list[str] | None = None,
    competitors: list[str] | None = None,
    hashtags: list[str] | None = None,
    influencer_names: list[str] | None = None,
    topic_list: list[str] | None = None,
    collection: dict[str, Any] | None = None,
    task_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from zoneinfo import ZoneInfo

    from app.core.tenant_context import current_tenant_id
    from app.models import Tenant
    from app.tasks.cron import next_run_at, resolve_tz, validate_cron
    from app.utils.date_parsing import parse_date
    from tests.shared.legacy_schedules import LegacySchedules, schedule_rows
    from tests.shared.legacy_task_edits import update_legacy_schedule
    from tests.shared.legacy_task_inputs import build_dates_payload

    plan_block = None
    if task_plan is not None:
        from app.services.task_creation import TaskPlanCreateConflict, resolve_task_plan_create
        from app.services.task_plans import TaskPlanError

        try:
            prepared_plan = resolve_task_plan_create(
                task_plan,
                requested_cron=cron,
                requested_scenario_id=scenario_id,
                requested_source_ids=source_ids,
                enforce_source_match=source_ids is not None,
                conflict_order=("cron_expr", "source_ids", "scenario_id"),
            )
            plan_block = dict(task_plan)
            if collection is not None:
                return {"error": "collection is defined by task_plan; omit the legacy collection field"}
            if start_date is not None or end_date is not None:
                return {"error": "date fields are defined by task_plan.window; omit legacy date fields"}
            cron = prepared_plan.cron_expr
            source_ids = list(prepared_plan.source_ids) if prepared_plan.source_scope == "selected" else []
            scenario_id = prepared_plan.scenario_id
            collection = dict(task_plan.get("collection") or {})
            if prepared_plan.plan.window and prepared_plan.plan.window.type in {"fixed", "since"}:
                start_date = prepared_plan.plan.window.start.isoformat()
                end_date = prepared_plan.plan.window.end.isoformat() if prepared_plan.plan.window.end else None
        except TaskPlanCreateConflict as error:
            messages = {
                "cron_expr": "cron conflicts with task_plan.trigger; provide matching values",
                "source_ids": "source_ids conflicts with task_plan.source_ids",
                "scenario_id": "scenario_id conflicts with task_plan.scenario_id",
            }
            return {"error": messages[error.field]}
        except TaskPlanError as error:
            return {"error": str(error)}

    missing = _missing_task_fields(cron=cron, job_type=job_type, start_date=start_date)
    if plan_block is not None and prepared_plan.plan.window and prepared_plan.plan.window.type == "rolling":
        missing = [item for item in missing if not item.startswith("start_date ")]
    if missing:
        # Refused before anything is written: the same turn asks the owner for
        # what is missing instead of leaving a scheduled task nobody can run.
        return {
            "error": "Не хватает данных задачи: " + ", ".join(missing),
            "missing": [value.split(" ", 1)[0] for value in missing],
        }

    job_types = _get_job_types()
    if job_type not in job_types:
        return {"error": f"Unknown job_type: {job_type!r}. Use one of: {', '.join(job_types)}"}
    if not validate_cron(cron):
        return {"error": f"Invalid cron expression: {cron!r}"}
    if await schedule_rows.get(name=name):
        return {"error": f"Task {name!r} already exists"}

    from app.services.monitoring.selection import SelectionError, build_selection_payload

    payload: dict[str, Any] = {}
    try:
        payload = build_selection_payload(
            tracked_users=tracked_users,
            keywords=keywords_list,
            keywords_match=keywords_match,
            existing=payload,
        )
    except SelectionError as error:
        return {"error": f"Некорректная выборка задачи: {error}"}
    if deactivate_after_success:
        # A trial run the owner agreed to stop after success. Stored on the
        # task, so the scheduler reads the same decision the owner made.
        payload["deactivate_after_success"] = True
    if period:
        payload["period"] = period
    # Specific analysis targets (brands, competitors, hashtags, …) live on the
    # task, never on the shared scenario — see `app/services/ai/param_registry.py`.
    for key, value in (
        ("brands", brands),
        ("competitors", competitors),
        ("hashtags", hashtags),
        ("influencer_names", influencer_names),
    ):
        if value:
            payload[key] = list(value)

    # collect/analyze need a content start date — without it a fresh source
    # drains the whole history from the first post (same rule as the web form).
    if LegacySchedules.requires_sources(job_type) and plan_block is None:
        start = parse_date(start_date)
        if start is None:
            return {"error": "Для задачи этого типа укажите start_date (с какой даты собирать контент, YYYY-MM-DD)"}
        end = parse_date(end_date)
        payload.update(build_dates_payload(start, end, force_refresh=bool(force_refresh)))
        if force_reanalyze:
            payload["force_reanalyze"] = True

    from app.services.collection.intent import (
        CollectionIntentError,
        apply_collection,
        collection_error_message,
    )

    try:
        payload = apply_collection(payload, collection or None, job_type=job_type)
    except CollectionIntentError as error:
        return {"error": collection_error_message(str(error))}

    if plan_block is not None:
        try:
            from app.services.task_creation import project_task_plan_create

            projected = project_task_plan_create(payload, prepared_plan, job_type=job_type)
            assert projected.payload is not None
            payload = projected.payload
        except ValueError as error:
            return {"error": str(error)}

    # The workspace zone, same rule as the web form and the runner: a task
    # created here in the global zone would shift by the offset on its first fire.
    tenant = await Tenant.objects.get(id=current_tenant_id())
    tz = resolve_tz(tenant)
    if plan_block is not None:
        from app.services.task_plans import task_plan_timezone

        try:
            tz = task_plan_timezone(plan_block, tz)
        except ValueError as error:
            return {"error": str(error)}
    try:
        if source_ids is not None and any(
            type(value) is not int or not 0 < value <= _MAX_PG_INTEGER for value in source_ids
        ):
            return {"error": "Source ids must be positive PostgreSQL INTEGER values"}
        from app.core.permissions import get_current_user
        from tests.shared.legacy_task_creation import create_task_with_sources

        task = await create_task_with_sources(
            task_values={
                "name": name,
                "cron_expr": cron,
                "job_type": job_type,
                "payload": payload,
                "agent_scenario_id": scenario_id,
                "is_active": plan_block is None,
                "next_run_at": next_run_at(cron, tz),
            },
            source_ids=source_ids,
            tenant_id=current_tenant_id(),
            canonical_owner_id=getattr(get_current_user(), "id", None),
        )
    except ValueError as error:
        return {"error": str(error)}
    result: dict[str, Any] = {
        "status": "created",
        "id": task.id,
        "task_url": agent_task_url(task.id),
        "name": task.name,
        "next_run_at": (
            task.next_run_at.astimezone(ZoneInfo(tz)).strftime("%d.%m.%Y %H:%M") if task.next_run_at else None
        ),
    }

    if plan_block is not None:
        try:
            from app.services.billing.payer import consent_current_user_as_task_payer

            await consent_current_user_as_task_payer(task.id)
            await update_legacy_schedule(task.id, is_active=True)
            result["active"] = True
        except Exception:
            # Keep the task available for explicit setup, but never activate an
            # AI plan until the authenticated owner has consented to its payer.
            result["active"] = False
            result["billing_consent_required"] = True
            result["billing_error"] = "Настройте личный AI-бюджет и подтвердите оплату задачи в настройках"

    # Hint when the bound scenario wants specific targets the task does not
    # carry — the analysis would otherwise have nothing to aim at. Surfaced as
    # a warning, never a hard error: brand_mentions without a brand list can
    # still detect mentions, just unfocused.
    if scenario_id:
        from app.models import AgentScenario
        from app.services.ai.param_registry import missing_target_params

        scenario = await AgentScenario.objects.get(id=scenario_id)
        if scenario is not None:
            missing = missing_target_params(scenario.analysis_types, payload)
            if missing:
                result["warnings"] = [
                    f"Сценарий «{scenario.name}» использует {m}, но в задаче не указан" for m in missing
                ]

    return result


async def task_remove(name: str) -> dict[str, Any]:
    from tests.shared.legacy_schedules import schedule_rows
    from tests.shared.legacy_task_deletion import delete_legacy_schedules

    task = await schedule_rows.get(name=name)
    if task is None:
        return {"status": "not_found", "name": name}
    try:
        deleted = await delete_legacy_schedules(id=task.id, name=name)
    except LegacyExecutionTransferred as error:
        return _transferred_schedule(error)
    return {"status": "deleted" if deleted else "not_found", "name": name}


async def task_update(
    name: str,
    job_type: str | None = None,
    cron: str | None = None,
    source_ids: list[int] | None = None,
    tracked_users: list[str] | None = None,
    keywords_list: list[str] | None = None,
    keywords_match: str | None = None,
    scenario_id: int | None = None,
    clear_scenario: bool = False,
    period: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    force_refresh: bool | None = None,
    force_reanalyze: bool | None = None,
    brands: list[str] | None = None,
    competitors: list[str] | None = None,
    hashtags: list[str] | None = None,
    influencer_names: list[str] | None = None,
    topic_list: list[str] | None = None,
    deactivate_after_success: bool | None = None,
    collection: dict[str, Any] | None = None,
    task_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from app.core.database import new_session
    from app.core.tenant_context import current_tenant_id
    from app.models import Tenant
    from app.tasks.cron import next_run_at, resolve_tz, validate_cron
    from app.utils.date_parsing import parse_date
    from tests.shared.legacy_schedules import LegacySchedules, schedule_rows
    from tests.shared.legacy_source_links import LegacySourceLinks
    from tests.shared.legacy_task_edits import update_legacy_schedule
    from tests.shared.legacy_task_inputs import build_dates_payload

    session = new_session()
    try:
        async with session.begin():
            manager = LegacySchedules()
            task = await schedule_rows.get(name=name, session=session)
            if task is None:
                return {"error": f"Task {name!r} not found"}
            task = await manager._lock_task_for_mutation(session, task.id)
            if task is None:
                return {"error": f"Task {name!r} not found"}
            original_job_type = task.job_type
            original_cron = task.cron_expr
            existing_plan = (task.payload or {}).get("task_plan")
            from app.services.task_plans import prepare_task_plan_update

            policy_input = {}
            for key, value in (
                ("source_ids", source_ids),
                ("agent_scenario_id", scenario_id),
                ("cron_expr", cron),
                ("collection", collection),
                ("start_date", start_date),
                ("end_date", end_date),
            ):
                if value is not None:
                    policy_input[key] = value
            if clear_scenario:
                policy_input["agent_scenario_id"] = None
            if task_plan is not None:
                policy_input["task_plan"] = task_plan
            try:
                mutation = prepare_task_plan_update(task.payload, policy_input, job_type=job_type or task.job_type)
            except ValueError as error:
                return {"error": str(error)}
            parsed_plan = mutation.plan if task_plan is not None else None
            clearing_existing_plan = mutation.cleared
            if clearing_existing_plan:
                existing_plan = None
            if parsed_plan is not None:
                cron = mutation.changes["cron_expr"]
                source_ids = mutation.changes["source_ids"]
                scenario_id = parsed_plan.scenario_id
                collection = None
                if parsed_plan.window and parsed_plan.window.type in {"fixed", "since"}:
                    start_date = parsed_plan.window.start.isoformat()
                    end_date = parsed_plan.window.end.isoformat() if parsed_plan.window.end else None
            if source_ids is not None and any(
                type(value) is not int or not 0 < value <= _MAX_PG_INTEGER for value in source_ids
            ):
                return {"error": "Source ids must be positive PostgreSQL INTEGER values"}

            job_types = _get_job_types()
            if job_type is not None and job_type not in job_types:
                return {"error": f"Unknown job_type: {job_type!r}. Use one of: {', '.join(job_types)}"}
            if cron is not None and not validate_cron(cron):
                return {"error": f"Invalid cron expression: {cron!r}"}
            if clear_scenario and scenario_id is not None:
                return {"error": "Нельзя одновременно передать scenario_id и clear_scenario=true"}

            from app.services.monitoring.selection import SelectionError, build_selection_payload

            # Build updated payload by merging into existing payload
            updated_payload = dict(task.payload) if task.payload else {}
            # The removed author-selection key never survives a task update.
            try:
                updated_payload = build_selection_payload(
                    tracked_users=tracked_users,
                    keywords=keywords_list,
                    keywords_match=keywords_match,
                    existing=updated_payload,
                )
            except SelectionError as error:
                return {"error": f"Некорректная выборка задачи: {error}"}
            if period is not None:
                updated_payload["period"] = period
            for key, value in (
                ("brands", brands),
                ("competitors", competitors),
                ("hashtags", hashtags),
                ("influencer_names", influencer_names),
                ("topic_list", topic_list),
            ):
                if value is not None:
                    updated_payload[key] = list(value)

            for field, value in (("start_date", start_date), ("end_date", end_date)):
                if value is not None and parse_date(value) is None:
                    return {"error": f"Некорректная {field}: {value!r} (ожидается YYYY-MM-DD)"}
            new_job_type = job_type if job_type is not None else task.job_type
            existing_dates = (task.payload or {}).get("cli_dates") or {}
            if LegacySchedules.requires_sources(new_job_type) and parsed_plan is None and existing_plan is None:
                start = (
                    parse_date(start_date) if start_date is not None else parse_date(existing_dates.get("start_date"))
                )
                end = parse_date(end_date) if end_date is not None else parse_date(existing_dates.get("end_date"))
                changed_type = job_type is not None and new_job_type != task.job_type
                changed_window = start_date is not None or end_date is not None or force_refresh is not None
                if start is None and (changed_type or changed_window):
                    return {
                        "error": "Для задачи этого типа укажите start_date "
                        "(с какой даты собирать контент, YYYY-MM-DD)"
                    }
                if start is not None and end is not None and start > end:
                    return {"error": "start_date не может быть позже end_date"}
                if start is not None and (changed_type or changed_window):
                    refresh = (
                        force_refresh
                        if force_refresh is not None
                        else bool((task.payload or {}).get("force_refresh", False))
                    )
                    updated_payload.update(build_dates_payload(start, end, force_refresh=refresh))
                if force_reanalyze is not None:
                    updated_payload["force_reanalyze"] = force_reanalyze

            # Determine new job_type
            new_job_type = job_type if job_type is not None else task.job_type
            new_cron = cron if cron is not None else task.cron_expr

            if deactivate_after_success is not None:
                # Same key the scheduler reads; clearing it returns the task to a
                # normal recurring schedule.
                if deactivate_after_success:
                    updated_payload["deactivate_after_success"] = True
                else:
                    updated_payload.pop("deactivate_after_success", None)

            from app.services.collection.intent import (
                CollectionIntentError,
                apply_collection,
                collection_error_message,
            )

            if collection is not None or (job_type is not None and new_job_type != task.job_type):
                collection_raw = (collection or None) if collection is not None else updated_payload.get("collection")
                try:
                    updated_payload = apply_collection(updated_payload, collection_raw, job_type=new_job_type)
                except CollectionIntentError as error:
                    return {"error": collection_error_message(str(error))}

            if task_plan is not None:
                from app.services.task_plans import apply_parsed_task_plan

                try:
                    updated_payload = apply_parsed_task_plan(updated_payload, parsed_plan, job_type=new_job_type)
                except ValueError as error:
                    return {"error": str(error)}
            elif (task.payload or {}).get("task_plan") is not None and existing_plan is None:
                from app.services.task_plans import apply_task_plan

                # Explicitly clear the plan block and its collection/date
                # projection when the task becomes a digest or another legacy type.
                updated_payload = apply_task_plan(updated_payload, None, job_type=new_job_type)

            # Compute next_run_at if cron changed
            tenant = await Tenant.objects.get(id=current_tenant_id(), session=session)
            updates: dict[str, Any] = {
                "job_type": new_job_type,
                "payload": updated_payload,
            }
            # A field the caller did not send keeps its current value. Writing
            # `agent_scenario_id: None` on every update silently unbound the task's
            # scenario — the analysis then ran without its methodology. The same
            # happened to the trial flag, which was set after the payload was written
            # and therefore never saved at all.
            if clearing_existing_plan:
                updates["agent_scenario_id"] = mutation.changes["agent_scenario_id"]
            elif clear_scenario:
                updates["agent_scenario_id"] = None
            elif scenario_id is not None:
                updates["agent_scenario_id"] = scenario_id
            elif task_plan is not None:
                # A complete plan replaces the relationship too, including an
                # explicit empty scenario choice.
                updates["agent_scenario_id"] = parsed_plan.scenario_id
            if cron is not None and (cron != task.cron_expr or task_plan is not None):
                updates["cron_expr"] = cron
                tz = resolve_tz(tenant)
                if task_plan is not None:
                    from app.services.task_plans import task_plan_timezone

                    tz = task_plan_timezone(task_plan, tz)
                updates["next_run_at"] = next_run_at(new_cron, tz)
            if deactivate_after_success is not None:
                # A trial task gets a live schedule back: it had been switched off
                # after its success, so re-arming means the next run must be planned.
                updates["is_active"] = True
                if cron is None or cron == task.cron_expr:
                    updates["next_run_at"] = next_run_at(new_cron, resolve_tz(tenant))

            await update_legacy_schedule(task.id, session=session, **updates)
            if source_ids is not None:
                await LegacySourceLinks().set_sources(task.id, source_ids, session=session)

            changes: dict[str, Any] = {
                "status": "updated",
                "id": task.id,
                "task_url": agent_task_url(task.id),
                "name": task.name,
            }
            if job_type:
                changes["old_job_type"] = original_job_type
                changes["new_job_type"] = job_type
            if cron:
                changes["old_cron"] = original_cron
                changes["new_cron"] = cron
            if source_ids is not None:
                changes["sources_updated"] = True
            return changes
    except LegacyExecutionTransferred as error:
        return _transferred_schedule(error)
    except ValueError as error:
        return {"error": str(error)}
    finally:
        await session.close()


async def task_pause(name: str, pause: bool = True) -> dict[str, Any]:
    from tests.shared.legacy_schedules import schedule_rows
    from tests.shared.legacy_task_edits import update_legacy_schedule

    task = await schedule_rows.get(name=name)
    if task is None:
        return {"error": f"Task {name!r} not found"}
    try:
        updated = await update_legacy_schedule(task.id, is_active=not pause)
    except LegacyExecutionTransferred as error:
        return _transferred_schedule(error)
    if updated is None:
        return {"error": f"Task {name!r} not found"}
    return {"status": "paused" if pause else "resumed", "name": name}


async def task_execute_once(
    request_id: str | None = None,
    plan: dict[str, Any] | None = None,
    job_type: str = "analyze",
    **extra: Any,
) -> dict[str, Any]:
    """Queue one bounded collect/analyze run through the common admission service."""
    try:
        command = TaskLaunchArguments.model_validate(
            {"request_id": request_id, "plan": plan, "job_type": job_type, **extra}
        ).to_command()
    except ValidationError:
        return task_launch_tool_error("request_invalid")

    from app.jobs.source_activity import SourceJobBusy
    from app.models.managers.personal_billing_manager import PersonalBillingUnavailable
    from app.services.task_plans import TaskPlanError
    from app.services.tenancy.entitlements import EntitlementDenied
    from tests.shared.legacy_task_contracts import TaskLaunchError, task_plan_tool_error
    from tests.shared.legacy_task_launch import launch_social_task

    try:
        return await launch_social_task(command.plan, request_id=command.request_id, job_type=command.job_type)
    except TaskPlanError as error:
        return task_plan_tool_error(error.code)
    except TaskLaunchError as error:
        return task_launch_tool_error(error.code)
    except EntitlementDenied as error:
        return {
            "error": "Task launch is denied by workspace policy.",
            "code": "entitlement_denied",
            "decision": error.decision.to_dict(),
        }
    except PermissionError:
        return task_launch_tool_error("launch_forbidden")
    except SourceJobBusy:
        return task_launch_tool_error("source_busy")
    except PersonalBillingUnavailable:
        return task_launch_tool_error("billing_unavailable")
    except Exception:
        return task_launch_tool_error("launch_unconfirmed")
