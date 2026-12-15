"""Dormant cutover of one already stopped, selected, standalone VK SEARCH lane.

No runtime wiring, grant issuer, credential material, dispatch or poller activation.
The only entry points reload policy and locked records; no bearer handles escape.
"""

import json
from dataclasses import dataclass
from hashlib import sha256

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.orm import load_only

from app.core.config import settings
from app.core.pii import decrypt_pii
from app.core.tenant_context import current_tenant_id, is_bypass
from app.models import AgentTask, Job, Platform, Source, TenantUser, User, UserCredential, WorkspaceRole
from app.models.actions.agent_action import BotAction
from app.models.billing.billing import PersonalBillingAccount, TaskBillingPayer
from app.models.billing.ledger import PersonalLLMLedgerEntry, PersonalLLMReservation
from app.models.managers.job_manager import JobManager
from app.models.notifications.delivery import NotificationDelivery
from app.models.planner import (
    LegacyTaskId,
    TaskLink,
    TaskParticipant,
    TaskPlanBinding,
    TaskPlanRevision,
    TaskRun,
    TaskTrigger,
)
from app.models.planner.execution_plan import VKCustodyReceipt, VKSearchConsentDraft
from app.models.scheduling.agent_task import agent_task_sources
from app.services.collection.planner import query_source_spec
from app.services.execution_plan_contracts import Binding, map_social_plan
from app.services.planner.canonical_tasks import task_service
from app.services.planner.legacy_migration import _agent_access_fingerprint, _agent_fingerprint
from app.services.private_vk_authority import (
    METHODS,
    Approval,
    Review,
    Target,
    Witness,
    digest,
    encode,
    require,
    reviewed_policy,
)
from app.services.social.vk_task_access import plan_required_methods
from app.services.task_execution_plans import _binding_vk_required_methods, _permits
from app.services.task_preparation import prepare_task_plan_create
from app.services.task_run_admission import CANONICAL_JOB_TYPE
from app.tasks.cron import next_run_at
from app.types import ActionType, PlatformType, SourceType

# An offline drain, NOT a lock strategy for online reads. Lock all ordinary
# writers, including absent rows/phantoms, not just cooperative service calls.
_FENCE = """
users tenants tenant_users workspace_roles workspace_role_permission
agent_tasks legacy_task_ids tasks task_links task_participants
sources platforms agent_task_sources task_plan_revisions task_bindings task_triggers
jobs task_runs user_credentials vk_search_consents vk_custody_receipts
task_billing_payers personal_billing_accounts personal_llm_reservations personal_llm_ledger_entries
bot_actions notification_deliveries collection_seen collected_items ai_analytics collection_candidates
""".split()


async def _one(db, stmt):
    rows = (
        await db.scalars(stmt.limit(2).execution_options(populate_existing=True).with_for_update(nowait=True))
    ).all()
    require(len(rows) == 1)
    return rows[0]


async def _fence(db, target, reviewer):
    require(db.in_transaction() and not db.new and not db.deleted and not db.dirty)
    await db.execute(text("SET LOCAL lock_timeout = '2s'"))
    await db.execute(text("SET LOCAL statement_timeout = '5s'"))
    await db.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    identity = await task_service._actor(db, ActionType.UPDATE, member_channel="web")
    tenant, actor, role = identity
    require((tenant, actor) == (target.tenant, target.principal) and actor != reviewer and role == "owner")
    require(
        _permits(identity, "source", ActionType.VIEW)
        and _permits(identity, "plannertask", ActionType.UPDATE)
        and _permits(identity, "agenttask", ActionType.UPDATE)
    )
    await _one(db, select(User.id).filter_by(id=reviewer, is_active=True))
    for uid in (actor, reviewer):
        member = await _one(
            db, select(TenantUser).filter_by(tenant_id=tenant, user_id=uid, channel="web", is_active=True)
        )
        await _one(db, select(WorkspaceRole.id).filter_by(id=member.role_id, codename="owner"))
    await JobManager.lock_source_admission(db, tenant)
    schema = (await db.connection()).dialect.identifier_preparer.quote_schema(settings.DB_SCHEMA)
    relations = ", ".join(f"{schema}.{name}" for name in _FENCE)
    await db.execute(text(f"LOCK TABLE {relations} IN SHARE ROW EXCLUSIVE MODE NOWAIT"))
    return identity, schema


async def _inventory(db, schema, t):
    # Bind physical database, schema and exact pre-existing history. Only
    # digests escape PostgreSQL, not content. Ownership is checked separately.
    home = (
        await db.execute(
            text(
                "SELECT current_database(), oid, (SELECT oid FROM pg_namespace WHERE nspname=:schema) "
                "FROM pg_database WHERE datname=current_database()"
            ),
            {"schema": settings.DB_SCHEMA},
        )
    ).one()
    pins = [list(home), settings.DB_SCHEMA]
    for table in ("sources", "collection_seen", "collected_items", "ai_analytics", "collection_candidates"):
        key = "id" if table == "sources" else "source_id"
        body = "to_jsonb(r)"
        if table == "sources":
            body += " - 'owner_task_id' - 'owner_card_id'"
        rows = (
            await db.execute(
                text(
                    f"SELECT tableoid::oid, id, encode(sha256(convert_to(({body})::text, 'UTF8')), 'hex') "
                    f"FROM {schema}.{table} r WHERE tenant_id=:tenant AND {key}=:id ORDER BY id LIMIT 2 FOR SHARE NOWAIT"
                ),
                {"tenant": t.tenant, "id": t.source},
            )
        ).all()
        # First reviewed cohort: one deduplicated prior item, no new ingestion or analysis.
        require(len(rows) == int(table in {"sources", "collection_seen", "collected_items"}))
        if table == "collected_items":
            item = rows[0][1]
        pins.append((table, [list(row) for row in rows]))
    return pins, item


def _definition(old, definition, t):
    vk = {"mode": "user", "credential_id": t.credential}
    prepared = prepare_task_plan_create(
        {},
        {
            "source_scope": "selected",
            "source_ids": [t.source],
            "vk_access": vk,
            "trigger": {"type": "schedule", "cron": old.cron_expr, "timezone": "UTC"},
        },
        job_type="collect",
    )
    require(encode("payload", old.payload) == encode("payload", prepared.payload))
    plan = map_social_plan(
        prepared.payload,
        job_type="collect",
        bindings=(Binding(name="vk", capability="vk.posts.read", resource_id=t.source, vk_access=vk),),
    )
    require(
        plan_required_methods(plan.social_plan) | _binding_vk_required_methods(plan)["vk"] | {"newsfeed.search"}
        == METHODS
    )
    # Require an exact canonical encoding, not a JSON parser's last duplicate key.
    raw = decrypt_pii(definition)
    require(raw == json.dumps({"plan": plan.model_dump(mode="json"), "methodology": {"scenarios": {}}}))
    return sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class _Cohort:
    review: Review
    alias: LegacyTaskId
    candidate: bool
    item: int
    trigger: int
    cron: str


async def _observe(db, t, reviewer, decision, issued, expires):
    identity, schema = await _fence(db, t, reviewer)
    tenant, actor, _ = identity
    alias = await _one(db, select(LegacyTaskId).filter_by(tenant_id=tenant, task_id=t.task))
    require(
        alias.legacy_namespace == "agent"
        and alias.resolution == "mapped"
        and isinstance(alias.details, dict)
        and alias.details.get("attached") is False
    )
    old = await _one(db, select(AgentTask).filter_by(tenant_id=tenant, id=alias.legacy_id))
    task = await task_service._task(db, t.task, identity, lock=True)
    require(
        task.owner_user_id == task.assignee_id == actor
        and task.status == "todo"
        and task.deleted_at is None
        and task.paused_at is None
        and task.title_encrypted == old.name
        and task.recurrence_source == "legacy_agent"
        and not old.is_active
        and old.next_run_at is None
        and old.job_type == "collect"
        and alias.source_fingerprint == _agent_fingerprint(old)
        and alias.access_fingerprint == _agent_access_fingerprint(old, actor, [t.source])
        and alias.details.get("source_ids") == [t.source]
    )
    for dependency in (
        select(TaskLink.from_task_id).where(or_(TaskLink.from_task_id == t.task, TaskLink.to_task_id == t.task)),
        select(TaskParticipant.user_id).filter_by(task_id=t.task),
        select(BotAction.id).filter_by(tenant_id=tenant),
        select(NotificationDelivery.id).filter_by(tenant_id=tenant),
    ):
        require(not await db.scalar(dependency.exists().select()))
    source = await _one(
        db,
        select(Source).where(
            or_(Source.id == t.source, Source.owner_task_id == old.id, Source.owner_card_id == t.task)
        ),
    )
    require(
        source.tenant_id == tenant
        and source.id == t.source
        and source.lane_private
        and not source.is_active
        and source.owner_user_id is None
        and source.source_type == SourceType.SEARCH
    )
    candidate = source.owner_card_id is not None
    require((source.owner_task_id, source.owner_card_id) == ((None, task.id) if candidate else (old.id, None)))
    details = dict(alias.details)
    if candidate:
        require(details.pop("execution_owner", None) == "task_trigger")
    else:
        require("execution_owner" not in details)
    require(
        isinstance(source.params, dict)
        and isinstance(source.params.get("query"), str)
        and source.params["query"].strip()
    )
    spec = query_source_spec(task_id=old.id, platform="vk", query=source.params["query"])
    require(source.params == spec.params and source.external_id == spec.external_id)
    await _one(db, select(Platform.id).filter_by(id=source.platform_id, platform_type=PlatformType.VK, is_active=True))
    links = agent_task_sources.c
    link = (
        await db.execute(
            select(links.agent_task_id, links.source_id)
            .where(or_(links.source_id == t.source, links.agent_task_id == old.id))
            .limit(2)
            .with_for_update(nowait=True)
        )
    ).all()
    require(link == [(old.id, t.source)])
    revision = await _one(db, select(TaskPlanRevision).filter_by(tenant_id=tenant, task_id=t.task))
    binding = await _one(
        db, select(TaskPlanBinding).where(or_(TaskPlanBinding.source_id == t.source, TaskPlanBinding.task_id == t.task))
    )
    trigger = await _one(db, select(TaskTrigger).filter_by(tenant_id=tenant, task_id=t.task))
    require(
        binding.tenant_id == tenant
        and binding.task_id == t.task
        and binding.source_id == t.source
        and binding.kind == "social_source"
        and binding.name == t.binding == "vk"
        and binding.revision == t.revision == revision.revision == trigger.revision == 1
        and revision.scheduled_principal_id == trigger.principal_id == actor
        and not trigger.enabled
        and trigger.next_due_at is None
        and trigger.timezone_name == "UTC"
        and trigger.cron_expression == old.cron_expr
    )
    c = await _one(
        db,
        select(UserCredential)
        .options(
            load_only(
                UserCredential.id,
                UserCredential.vk_search_epoch,
                UserCredential.meta,
                UserCredential.expires_at,
            )
        )
        .filter_by(id=t.credential, platform="vk", kind="user_token", is_active=True, user_id=actor),
    )
    require(
        c.vk_search_epoch is not None
        and isinstance(c.meta, dict)
        and set(c.meta) == {"user_id", "app_id"}
        and c.expires_at is not None
        and settings.PERSONAL_BILLING_ENABLED
    )
    payer = await _one(db, select(TaskBillingPayer).filter_by(tenant_id=tenant, agent_task_id=old.id))
    account = await _one(db, select(PersonalBillingAccount).filter_by(user_id=actor, is_active=True))
    require(payer.payer_user_id == payer.consented_by_user_id == actor and account.configured_at is not None)
    for model in (PersonalLLMReservation, PersonalLLMLedgerEntry):
        require(not await db.scalar(select(model.id).filter_by(account_id=account.id).limit(1)))
    history, item = await _inventory(db, schema, t)
    pins = digest(
        "inventory",
        history,
        alias.source_fingerprint,
        alias.access_fingerprint,
        details,
        task.visibility,
        task.updated_at,
        trigger.id,
        trigger.updated_at,
        payer.id,
        payer.consent_version,
        payer.consented_at,
        account.id,
        account.configured_at,
        account.policy_version,
        str(account.daily_limit_usd),
    )
    review = Review(
        t,
        decision,
        reviewer,
        issued,
        expires,
        task.version,
        old.id,
        alias.id,
        next_run_at(old.cron_expr, "UTC", after=issued),
        _definition(old, revision.definition_encrypted, t),
        pins,
        c.vk_search_epoch,
        c.meta["user_id"],
        c.meta["app_id"],
        c.expires_at,
    )
    return _Cohort(review, alias, candidate, item, trigger.id, old.cron_expr)


async def _settlement(db, cohort, now):
    r = cohort.review
    t = r.target

    async def pair(model):
        return (
            await db.scalars(
                select(model)
                .filter_by(tenant_id=t.tenant)
                .order_by(model.id)
                .limit(2)
                .execution_options(populate_existing=True)
                .with_for_update(nowait=True)
            )
        ).all()

    jobs, runs = await pair(Job), await pair(TaskRun)
    if not jobs and not runs:
        return r.first_due, None
    # No partials, ambiguous outcomes, new ingestion, spend, multiple jobs or
    # multiple runs. This single-item, no-charge subset is stricter than C7.
    require(cohort.candidate and len(jobs) == len(runs) == 1)
    job, run = jobs[0], runs[0]
    require(
        run.task_id == t.task
        and run.revision == t.revision
        and run.trigger_id == cohort.trigger
        and run.occurrence_at == run.effective_at == job.run_at == r.first_due
        and job.finished_at is not None
        and r.first_due <= job.finished_at <= now
        and job.id == run.job_id
        and job.task_run_id == run.id
        and job.agent_task_id is None
        and job.initiated_by_user_id == run.principal_id == run.payer_user_id == t.principal
        and job.job_type == CANONICAL_JOB_TYPE
        and job.status == run.status == "done"
        and job.error is None
        and job.llm_cost == 0
        and run.checkpoint_encrypted is None
        and job.result == {"status": "done", "coverage": "complete"}
    )
    expected = {
        "coverage": "complete",
        "steps": {
            "read_posts": {
                "status": "done",
                "count": 1,
                "sources": [
                    {"source_id": t.source, "staged_items": 0},
                    {"source_id": t.source, "status": "done", "count": 1},
                ],
            }
        },
        "artifacts": {"read_posts": [{"kind": "collected", "id": cohort.item, "source_ids": [t.source]}]},
    }
    require(encode("result", run.result) == encode("result", expected))
    require(run.fingerprint == digest("occurrence", r.decision, r.first_due, r.definition))
    return next_run_at(cohort.cron, "UTC", after=r.first_due), digest(
        "settled-no-charge",
        job.id,
        run.id,
        run.fingerprint,
        job.finished_at,
        run.result,
        job.result,
        sha256(run.admitted_inputs_encrypted.encode()).hexdigest(),
    )


def _intent(review, evidence, generation, cursor, settlement, *, reverse):
    t = review.target
    return dict(
        tenant_id=t.tenant,
        decision_id=review.decision,
        reverse=reverse,
        source_id=t.source,
        original_schedule=review.schedule,
        task_id=t.task,
        operator_id=t.principal,
        reviewer_id=review.reviewer,
        first_due=review.first_due,
        cursor_at=cursor,
        evidence=evidence,
        consent_version=generation,
        settlement=settlement,
    )


async def _fresh(db, target, witness, policy):
    require(isinstance(target, Target) and isinstance(witness, Witness))
    require(
        all(
            type(i) is int and i > 0
            for i in (target.tenant, target.principal, target.task, target.source, target.credential, target.revision)
        )
    )
    # No evidence lookup under caller-provided tenant context without the same
    # trusted workspace/actor. Re-read the exact decision under the writer fence.

    require(
        not is_bypass()
        and current_tenant_id() == target.tenant == policy.tenant
        and target.principal == policy.operator_id
    )
    stmt = select(VKSearchConsentDraft).filter_by(tenant_id=target.tenant, task_id=target.task)
    row = (await db.scalars(stmt.limit(1).execution_options(populate_existing=True))).first()
    require(row is not None and row.decision_id == witness.decision and row.withdrawn_at is None)
    cohort = await _observe(db, target, policy.reviewer_id, row.decision_id, row.decided_at, row.expires_at)
    row = await _one(db, stmt)
    now = await db.scalar(select(func.clock_timestamp()))
    r = cohort.review
    fields = policy.verify(r, witness, now)
    require(row.withdrawn_at is None and all(getattr(row, k) == v for k, v in fields.items()))
    generation = await db.scalar(
        select(text("xmin::text"))
        .select_from(VKSearchConsentDraft)
        .filter_by(decision_id=r.decision, tenant_id=target.tenant)
    )
    evidence = fields["evidence_sha256"]
    query = select(VKCustodyReceipt).filter_by(tenant_id=target.tenant, source_id=target.source)
    rows = (
        await db.scalars(
            query.order_by(VKCustodyReceipt.reverse)
            .execution_options(populate_existing=True)
            .with_for_update(nowait=True)
        )
    ).all()
    used = [record for record in rows if record.consumed_at is not None]
    require(len(used) == int(cohort.candidate))
    if used:
        first = _intent(r, evidence, generation, r.first_due, None, reverse=False)
        require(all(getattr(used[0], k) == v for k, v in first.items()))
    cursor, settlement = await _settlement(db, cohort, now)
    return cohort, _intent(r, evidence, generation, cursor, settlement, reverse=cohort.candidate)


async def check_private_revision(
    db, target: Target, witness: Witness, *, boundary, item_id=None, method=None, run_id=None
):
    """Revalidate at every internal boundary. No persisted handle, fallback or bearer token."""
    policy = reviewed_policy()
    require(db.in_transaction() and not db.new and not db.deleted and not db.dirty)
    cohort, intent = await _fresh(db, target, witness, policy)
    if boundary == "publish":
        require(not cohort.candidate)
    else:
        require(cohort.candidate and boundary in {"manual", "scheduled", "fetch", "history", "result", "replay"})
    if boundary == "fetch":
        require(method in METHODS)
    else:
        require(method is None)
    if boundary not in {"result", "replay"}:
        require(run_id is None)
    if boundary in {"history", "result", "replay"}:
        require(type(item_id) is int and item_id == cohort.item)
        if boundary != "history":
            require(intent["settlement"] is not None and type(run_id) is int)
            require(
                run_id
                == await _one(
                    db,
                    select(TaskRun.id).filter_by(
                        tenant_id=target.tenant, task_id=target.task, revision=target.revision
                    ),
                )
            )
        return cohort.item
    require(item_id is None and intent["settlement"] is None)
    require(await db.scalar(select(func.clock_timestamp())) < intent["cursor_at"])
    return target.source


async def move_private_lane(db, target: Target, witness: Witness, approvals: Approval):
    """Caller owns the outer transaction. No production path provisions a sealed decision."""
    policy = reviewed_policy()
    require(db.in_transaction() and not db.new and not db.deleted and not db.dirty)
    async with db.begin_nested():
        cohort, intent = await _fresh(db, target, witness, policy)
        policy.movement(intent, approvals)
        require(await db.scalar(select(func.clock_timestamp())) < intent["cursor_at"])
        # PREPARED -> OLD_STOPPED. The original immutable links remain in place,
        # with the same execution-owner fence as the reviewed compatibility writer.
        alias = cohort.alias
        if not cohort.candidate:
            alias.details = {**alias.details, "execution_owner": "task_trigger"}
            await db.flush()
        statement = (
            update(VKCustodyReceipt)
            .filter_by(**intent)
            .where(VKCustodyReceipt.consumed_at.is_(None))
            .values(challenge=approvals.commitment())
            .returning(VKCustodyReceipt.decision_id)
            .execution_options(synchronize_session=False)
        )
        require((await db.scalar(statement)) == witness.decision)
        if cohort.candidate:
            alias.details = {k: v for k, v in alias.details.items() if k != "execution_owner"}
            await db.flush()
        r = cohort.review
        after = await _observe(db, target, r.reviewer, r.decision, r.issued, r.expires)
        require(after.candidate != cohort.candidate and after.review == r)
        require(
            not await db.scalar(
                select(Source.id).where(Source.id == target.source, Source.available_for_task_binding(target.tenant))
            )
        )
        row = await _one(db, select(VKCustodyReceipt).filter_by(**intent))
        require(row.consumed_at is not None and row.challenge is None)
        require(await db.scalar(select(func.clock_timestamp())) < min(intent["cursor_at"], r.expires))
        return ("REVERSED" if cohort.candidate else "CANDIDATE"), intent["cursor_at"]
