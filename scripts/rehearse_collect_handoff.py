"""One scheduled VK collection, one writer. Private PostgreSQL rehearsal only."""

from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy import or_, select, text
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs.claim_outcomes import JobClaim, JobOutcomeReceipt, OutcomeAck
from app.models import CollectedItem, Job, Source
from app.models.managers.job_manager import JobManager
from app.models.managers.personal_billing_manager import PersonalBillingUnavailable
from app.models.planner import LegacyTaskId, TaskLink, TaskParticipant, TaskPlanRevision, TaskRun, TaskTrigger
from app.services.billing.payer import resolve_scheduled_task_payer
from app.services.execution_plan_contracts import Binding, ExecutionPlanError, map_social_plan
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.legacy_migration import LegacyMappingConflict, _agent_access_fingerprint, _agent_fingerprint
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_execution_plans import _permits, execution_plan_service
from app.services.task_plans import TaskPlanError, apply_parsed_task_plan, read_saved_task_plan
from app.services.task_run_admission import CANONICAL_JOB_TYPE, _digest
from app.services.task_run_triggers import task_trigger_service
from app.tasks.cron import next_run_at
from app.types import ActionType
from scripts.backfill_legacy_tasks import _canonical_values_from_agent
from scripts.migrations.schedule_archive import schedule_model
from scripts.migrations.schedule_transfer import _agent_source_ids, compatibility_writer
from scripts.rehearse_task_fence import _check_target


def _require(condition, code):
    if not condition:
        raise LegacyMappingConflict(code)


async def _locked(db, schedule_id):
    await _check_target(db)
    identity = await task_service._actor(db, ActionType.UPDATE, member_channel="web")
    tenant, actor, role = identity
    if role != "owner" or not _permits(identity, "agenttask", ActionType.UPDATE):
        raise PermissionError("handoff_denied")
    _require(type(schedule_id) is int and schedule_id > 0, "invalid_schedule")
    await JobManager.lock_source_admission(db, tenant)
    schedule = await schedule_model(db)
    row = await db.scalar(select(schedule).filter_by(tenant_id=tenant, id=schedule_id).with_for_update())
    alias = await db.scalar(
        select(LegacyTaskId)
        .filter_by(tenant_id=tenant, legacy_namespace="agent", legacy_id=schedule_id, resolution="mapped")
        .with_for_update()
    )
    _require(
        row is not None
        and alias is not None
        and isinstance(alias.details, dict)
        and alias.details.get("attached") is False,
        "standalone_required",
    )
    task = await task_service._task(db, alias.task_id, identity, lock=True)
    other_alias = select(LegacyTaskId.id).where(LegacyTaskId.task_id == task.id, LegacyTaskId.id != alias.id)
    linked_task = select(TaskLink.from_task_id).where(
        or_(TaskLink.from_task_id == task.id, TaskLink.to_task_id == task.id)
    )
    participant = select(TaskParticipant.user_id).where(TaskParticipant.task_id == task.id)
    for dependency in (other_alias, linked_task, participant):
        _require(not await db.scalar(dependency.exists().select()), "standalone_required")
    links = await _agent_source_ids(db, row)
    _require(
        task.owner_user_id == task.assignee_id == actor
        and task.title_encrypted == row.name
        and alias.source_fingerprint == _agent_fingerprint(row)
        and alias.access_fingerprint == _agent_access_fingerprint(row, actor, links)
        and alias.details.get("source_ids") == links,
        "mapping_drift",
    )
    _require(not await db.scalar(select(Job.id).where(Job.agent_task_id == row.id).limit(1)), "legacy_job_exists")
    _require(not await db.scalar(select(Source.id).where(Source.owner_task_id == row.id).limit(1)), "owned_source")
    _require(settings.PERSONAL_BILLING_ENABLED, "stored_payer_required")
    payer = await resolve_scheduled_task_payer(task_id=row.id, tenant_id=tenant)
    _require(payer.user_id == actor, "payer_mismatch")
    return row, alias, task, links


def _plan(row, links):
    saved = read_saved_task_plan(row.payload)
    _require(
        row.job_type == "collect"
        and not row.dry_run
        and not row.trigger_config
        and all(
            value is None
            for value in (
                row.trigger_type,
                row.action_type,
                row.agent_scenario_id,
                row.cooldown_seconds,
                row.rate_limit_per_hour,
                row.launch_key,
                row.launch_fingerprint,
                row.launch_job_id,
                row.last_run_at,
                row.last_status,
                row.last_error,
            )
        )
        and saved is not None
        and saved.source_scope == "selected"
        and saved.platforms == ("vk",)
        and saved.vk_access is not None
        and saved.vk_access.mode == "api"
        and saved.trigger.type == "schedule"
        and saved.trigger.cron == row.cron_expr
        and saved.trigger.timezone
        and saved.scenario_id is None
        and saved.pipeline is None
        and saved.digest_window is None
        and sorted(saved.source_ids) == links
        # Rehearsal cohorts only, not a limit on product bindings.
        and len(links) in (1, 2) and apply_parsed_task_plan({}, saved, job_type="collect") == row.payload,
        "unsupported_collection",
    )
    # Keep the original single-source definition reversible. For the pair,
    # preserve the saved order, not the numerical order of the legacy join.
    bindings = tuple(
        Binding(
            name="vk" if len(links) == 1 else f"src_{index}",
            capability="vk.posts.read",
            resource_id=source_id,
            vk_access=saved.vk_access.to_dict(),
        )
        for index, source_id in enumerate(saved.source_ids, 1)
    )
    return map_social_plan(row.payload, job_type="collect", bindings=bindings)


async def _candidate(db, schedule_id, expected_task_id, expected_version, expected_fingerprint):
    row, alias, task, links = await _locked(db, schedule_id)
    _require(
        "execution_owner" not in alias.details
        and row.is_active
        and row.next_run_at is not None
        and alias.source_fingerprint == expected_fingerprint
        and type(expected_task_id) is int
        and task.id == expected_task_id
        and type(expected_version) is int
        and task.version == expected_version
        and task.recurrence_source == "legacy_agent"
        and task.status == "todo"
        and task.series_id == task.id,
        "stale_handoff",
    )
    _require(
        not await db.scalar(
            select(TaskPlanRevision.revision).filter_by(tenant_id=row.tenant_id, task_id=task.id).limit(1)
        ),
        "revision_exists",
    )
    defaults = _canonical_values_from_agent(row, task.owner_user_id)
    _require(
        all(getattr(task, key) == value for key, value in defaults.items() if key not in {"version", "series_id"}),
        "mirror_drift",
    )
    plan = _plan(row, links)
    _require(task.paused_at is None, "paused_task")
    _require(
        next_run_at(row.cron_expr, plan.trigger.timezone, after=datetime.now(timezone.utc)) == row.next_run_at,
        "cursor_drift",
    )
    return row, alias, task, plan


async def review(schedule_id, *, expected_task_id, expected_version, expected_fingerprint):
    """Advisory only. Release all locks without committing; never return source details."""
    async with async_session_maker() as db:
        try:
            _, _, task, plan = await _candidate(
                db, schedule_id, expected_task_id, expected_version, expected_fingerprint
            )
            preview = await execution_plan_service.preview(task.id, plan.model_dump_json(), session=db)
            _require(preview["runnable"], "plan_unavailable")
        except (LegacyMappingConflict, ExecutionPlanError) as error:
            return {"status": "hold", "reason": str(error)}
        except (PermissionError, PlannerUnavailable, PersonalBillingUnavailable):
            return {"status": "hold", "reason": "authority_unavailable"}
        except TaskPlanError:
            return {"status": "hold", "reason": "unsupported_collection"}
        return {"status": "eligible", "binding_count": len(plan.bindings)}


async def switch(schedule_id, *, expected_task_id, expected_version, expected_fingerprint):
    """Revalidate the complete candidate independently of an earlier review."""
    async with async_session_maker() as db, db.begin():
        row, alias, task, plan = await _candidate(
            db, schedule_id, expected_task_id, expected_version, expected_fingerprint
        )
        projection = await task_service.get(task.id, session=db)
        template = CreateTask.model_validate(projection.model_dump(include=set(CreateTask.model_fields)))
        due = row.next_run_at
        row.is_active, row.next_run_at = False, None
        await db.flush()
        await compatibility_writer.refresh_agent(db, row)
        task.recurrence_source, task.series_template_encrypted = "planner", template.model_dump_json()
        await db.flush()
        revision = await execution_plan_service.publish(
            task.id, expected_version, plan.model_dump_json(), session=db, require_runnable=True
        )
        armed = await task_trigger_service.configure(
            task.id, revision=revision.revision, expected_version=revision.task_version, enabled=True, session=db
        )
        _require(armed.next_due_at == due, "cursor_drift")
        alias.details = {
            **alias.details,
            "execution_owner": "task_trigger",
            "handoff_version": armed.task_version,
            "first_due": due.isoformat(),
        }
        return armed


def _count(value):
    return type(value) is int and value >= 0


def _matches_collected(artifacts, returned):
    """The worker stores references only for returned rows, not for staged rows."""
    if not any(returned.values()):
        return artifacts == {}
    if not isinstance(artifacts, dict) or set(artifacts) != {"read_posts"}:
        return False
    refs = artifacts["read_posts"]
    if not isinstance(refs, list) or len(refs) != sum(returned.values()):
        return False
    seen = set()
    counts = dict.fromkeys(returned, 0)
    for ref in refs:
        if not isinstance(ref, dict) or set(ref) != {"kind", "id", "source_ids"} or ref["kind"] != "collected":
            return False
        key, ids = ref["id"], ref["source_ids"]
        if type(key) is not int or key <= 0 or key in seen:
            return False
        if not isinstance(ids, list) or len(ids) != 1 or type(ids[0]) is not int or ids[0] not in counts:
            return False
        seen.add(key)
        counts[ids[0]] += 1
    return counts == returned


def _complete_read(result, links):
    """Require one staging report and one successful read per selected source."""
    if (
        not isinstance(result, dict)
        or result.get("coverage") != "complete"
        or set(result) - {"steps", "coverage", "artifacts"}
    ):
        return False
    steps = result.get("steps")
    if not isinstance(steps, dict) or set(steps) != {"read_posts"}:
        return False
    read = steps["read_posts"]
    if not isinstance(read, dict) or set(read) != {"status", "count", "sources"} or read["status"] != "done":
        return False
    if not _count(read["count"]) or not isinstance(read["sources"], list):
        return False
    if not links or any(type(key) is not int or key <= 0 for key in links) or len(set(links)) != len(links):
        return False

    # _read_sources reports new staging; read_posts adds the selected count.
    # A deduplicated item can be selected without having been newly staged.
    staged, returned = set(), {}
    for part in read["sources"]:
        if not isinstance(part, dict) or type(part.get("source_id")) is not int or part["source_id"] not in links:
            return False
        key = part["source_id"]
        if set(part) == {"source_id", "staged_items"} and _count(part["staged_items"]) and key not in staged:
            staged.add(key)
        elif (
            set(part) == {"source_id", "status", "count"}
            and part["status"] == "done"
            and _count(part["count"])
            and key not in returned
        ):
            returned[key] = part["count"]
        else:
            return False
    return (
        staged == returned.keys() == set(links)
        and sum(returned.values()) == read["count"]
        and _matches_collected(result.get("artifacts", {}), returned)
    )


@contextmanager
def _receipt_lock():
    try:
        yield
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "55P03":
            raise LegacyMappingConflict("receipt_history_busy") from None
        raise


async def _lock_receipt_history(db, tenant_id, result):
    """Only after _complete_read. Pin identities through commit, never read bodies or infer the producing Job."""
    refs = result.get("artifacts", {}).get("read_posts", [])
    if not refs:
        return
    # Disposable cohort bound, not an application limit. Refuse rather than truncate.
    _require(len(refs) <= 2000 and all(ref["id"] <= 2147483647 for ref in refs), "receipt_history_bound")
    expected = {ref["id"]: ref["source_ids"][0] for ref in refs}
    rows = await db.execute(
        select(CollectedItem.id, CollectedItem.source_id)
        .where(CollectedItem.tenant_id == tenant_id, CollectedItem.id.in_(tuple(expected)))
        .order_by(CollectedItem.id)
        .with_for_update(read=True, nowait=True)
    )
    _require(dict(rows.all()) == expected, "receipt_history_drift")


def _joined_worker(receipt, job, run):
    """Match the trusted fixture's awaited execute_job return to its single claim.

    A terminal row can be visible during post-commit projection. Never build
    the receipt from that row. This drill cannot attest other workers or retries.
    """
    return (
        isinstance(receipt, JobOutcomeReceipt)
        and receipt.acknowledgement is OutcomeAck.DONE
        and receipt.task_projection_failed is False
        and receipt.notification_projection_failed is False
        and receipt.error is None
        and receipt.result == job.result
        and job.attempts == 1
        and job.started_at is not None
        and job.finished_at is not None
        and receipt.claim
        == JobClaim(
            job_id=job.id,
            tenant_id=run.tenant_id,
            job_type=CANONICAL_JOB_TYPE,
            agent_task_id=None,
            attempts=job.attempts,
            started_at=job.started_at,
            initiated_by_user_id=run.principal_id,
            task_run_id=run.id,
        )
    )


async def reverse(schedule_id, *, expected_task_id, worker_receipt: JobOutcomeReceipt | None = None):
    """Allow no occurrence, or one after joining the sole private fixture worker."""
    async with async_session_maker() as db, db.begin():
        await db.execute(text("SET LOCAL lock_timeout = '2s'"))
        await db.execute(text("SET LOCAL statement_timeout = '5s'"))
        row, alias, task, links = await _locked(db, schedule_id)
        _require(
            alias.details.get("execution_owner") == "task_trigger"
            and not row.is_active
            and row.next_run_at is None
            and type(expected_task_id) is int
            and task.id == expected_task_id
            and task.version == alias.details.get("handoff_version")
            and task.recurrence_source == "planner"
            and task.status == "in_progress",
            "stale_handoff",
        )
        plan = _plan(row, links)
        trigger = await db.scalar(
            select(TaskTrigger).filter_by(tenant_id=row.tenant_id, task_id=task.id).with_for_update()
        )
        _require(
            trigger is not None
            and trigger.enabled
            and trigger.revision == 1
            and trigger.principal_id == task.owner_user_id
            and trigger.cron_expression == row.cron_expr
            and trigger.timezone_name == plan.trigger.timezone,
            "trigger_drift",
        )
        stored = await execution_plan_service._revision(db, task)
        _require(stored is not None and stored.scheduled_principal_id == trigger.principal_id, "principal_drift")
        admission = await execution_plan_service.load_for_admission(task.id, trigger.revision, session=db)
        _require(admission.plan == plan, "plan_drift")
        due = datetime.fromisoformat(alias.details["first_due"])
        # Match the worker's Job -> Run order. Never wait on a worker while holding workspace locks.
        run_query = select(TaskRun).filter_by(tenant_id=row.tenant_id, task_id=task.id)
        job_query = select(Job).where(
            Job.tenant_id == row.tenant_id, Job.task_run_id.in_(run_query.with_only_columns(TaskRun.id))
        )
        with _receipt_lock():
            jobs = (await db.scalars(job_query.order_by(Job.id).limit(2).with_for_update(nowait=True))).all()
            runs = (await db.scalars(run_query.order_by(TaskRun.id).limit(2).with_for_update(nowait=True))).all()
        _require(len(runs) <= 1 and len(jobs) <= 1, "reconcile_history")
        _require(len(jobs) == len(runs), "unsettled_occurrence")
        _require(runs or worker_receipt is None, "unexpected_worker_receipt")
        if runs:
            run, job = runs[0], jobs[0]
            _require(
                run.status == "done"
                and _complete_read(run.result, links)
                and run.trigger_id == trigger.id
                and run.revision == trigger.revision
                and run.principal_id == trigger.principal_id
                and run.payer_user_id == admission.payer_user_id
                and run.checkpoint_encrypted is None
                and run.occurrence_at == run.effective_at == job.run_at == due
                and run.fingerprint
                == _digest(task.id, trigger.revision, trigger.principal_id, due.astimezone(timezone.utc).isoformat())
                and job.id == run.job_id
                and job.tenant_id == row.tenant_id
                and job.task_run_id == run.id
                and job.status == "done"
                and job.job_type == CANONICAL_JOB_TYPE
                and job.agent_task_id is None
                and job.initiated_by_user_id == run.principal_id
                and job.error is None
                and job.result == {"status": "done", "coverage": "complete"},
                "unsettled_occurrence",
            )
            _require(_joined_worker(worker_receipt, job, run), "worker_receipt_required")
            with _receipt_lock():
                await _lock_receipt_history(db, row.tenant_id, run.result)
            due = next_run_at(row.cron_expr, trigger.timezone_name, after=due)
        _require(trigger.next_due_at == due and due > datetime.now(timezone.utc), "cursor_drift")
        await task_trigger_service.configure(
            task.id, revision=trigger.revision, expected_version=task.version, enabled=False, session=db
        )
        task.recurrence_source = "legacy_agent"
        task.series_template_encrypted = _canonical_values_from_agent(row, task.owner_user_id)[
            "series_template_encrypted"
        ]
        task.status = "todo"
        alias.details = {k: v for k, v in alias.details.items() if k != "execution_owner"}
        row.is_active, row.next_run_at = True, due
        await db.flush()
        await compatibility_writer.refresh_agent(db, row)
        return due
