"""T96.C8. Simulate exclusive custody, not physical transfer, in a private test transaction."""

import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import or_, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.database import async_session_maker
from app.core.pii import decrypt_pii, encrypt_pii
from app.integrations.task_resources import ResolutionIssue
from app.models import AgentTask, CollectedItem, Job, Platform, Source, UserCredential
from app.models.billing.billing import PersonalBillingAccount, TaskBillingPayer
from app.models.collection.collection_seen import CollectionSeen
from app.models.planner import LegacyTaskId, TaskPlanBinding, TaskPlanRevision, TaskRun, TaskTrigger
from app.models.planner.execution_plan import VKSearchConsentDraft
from app.models.scheduling.agent_task import agent_task_sources
from app.services.billing.payer import configure_current_personal_account, consent_current_user_as_task_payer
from app.services.collection.planner import query_source_spec
from app.services.execution_plan_contracts import Binding, ExecutionPlanError, map_social_plan
from app.services.planner.canonical_tasks import task_service
from app.services.planner.legacy_migration import LegacyMappingConflict, project_legacy_task
from app.services.social.vk_task_access import plan_required_methods
from app.services.task_creation import create_task_with_sources, prepare_task_plan_create
from app.services.task_execution_plans import _binding_vk_required_methods, _permits, _resolve, execution_plan_service
from app.services.task_run_admission import CANONICAL_JOB_TYPE
from app.tasks.cron import next_run_at
from app.types import ActionType, PlatformType, SourceType
from scripts.rehearse_collect_handoff import _complete_read, _lock_receipt_history, _locked
from scripts.rehearse_task_fence import _check_target
from tests.planner import test_p22_t85_collect_handoff_db as handoff
from tests.security.p22_t96_private_rehearsal import (
    METHODS,
    READS,
    SCOPE,
    Grant,
    Hold,
    Review,
    Witnesses,
    digest,
    require,
)
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
drill = handoff.drill
CRON = "*/5 * * * *"


@pytest.fixture(autouse=True)
async def disposable():
    if require_isolated_schema() != "t12_drill":
        pytest.skip("requires disposable T96 t12_drill")
    async with async_session_maker() as db:
        await _check_target(db)
        assert (await db.scalars(text("SELECT version_num FROM t12_drill.alembic_version"))).all() == [
            "p22t96_vk_search_consent"
        ]


def _plan(source, credential):
    vk = {"mode": "user", "credential_id": credential}
    prepared = prepare_task_plan_create(
        {},
        {
            "source_scope": "selected",
            "source_ids": [source],
            "vk_access": vk,
            "trigger": {"type": "schedule", "cron": CRON, "timezone": "UTC"},
        },
        job_type="collect",
    )
    plan = map_social_plan(
        prepared.payload,
        job_type="collect",
        bindings=(Binding(name="vk", capability="vk.posts.read", resource_id=source, vk_access=vk),),
    )
    methods = plan_required_methods(plan.social_plan) | _binding_vk_required_methods(plan)["vk"] | {"newsfeed.search"}
    require(methods == METHODS)
    return prepared.payload, json.dumps({"plan": plan.model_dump(mode="json"), "methodology": {"scenarios": {}}})


async def _seed(workspace, source):
    tenant, actor = workspace.tenants[0].id, workspace.user.id
    async with async_session_maker() as db, db.begin():
        credential = UserCredential(
            user_id=actor,
            platform="vk",
            kind="user_token",
            secret_encrypted="synthetic",
            is_active=True,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
            meta={"user_id": 91, "app_id": 63},
        )
        db.add(credential)
        await db.flush()
        payload, raw = _plan(source, credential.id)
    # As in T85, create and project a disposable linked schedule. It never polls.
    old = await create_task_with_sources(
        task_values=dict(
            name="C8 fixture", job_type="collect", cron_expr=CRON, payload=payload, is_active=False, next_run_at=None
        ),
        source_ids=[source],
        tenant_id=tenant,
    )
    await configure_current_personal_account("5")
    await consent_current_user_as_task_payer(old.id)
    task = await project_legacy_task(tenant, "agent", old.id)
    key = dict(tenant_id=tenant, task_id=task.id, revision=1)
    async with async_session_maker() as db, db.begin():
        row = await db.get(Source, source)
        spec = query_source_spec(task_id=old.id, platform="vk", query="synthetic")
        row.source_type, row.params, row.external_id = SourceType.SEARCH, dict(spec.params), spec.external_id
        row.owner_task_id, row.is_active = old.id, False
        db.add(TaskPlanRevision(**key, scheduled_principal_id=actor, definition_encrypted=encrypt_pii(raw)))
        await db.flush()
        db.add(TaskPlanBinding(**key, name="vk", kind="social_source", source_id=source))
        db.add(TaskTrigger(**key, enabled=False, principal_id=actor, cron_expression=CRON, timezone_name="UTC"))
        db.add(CollectionSeen(tenant_id=tenant, source_id=source, external_id="seen", content_hash="b" * 64))
        item = CollectedItem(
            tenant_id=tenant,
            source_id=source,
            external_id="seen",
            content_hash="b" * 64,
            platform="vk",
            text="synthetic",
        )
        db.add(item)
        await db.flush()
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        tenant=tenant,
        actor=actor,
        source=source,
        task=task.id,
        schedule=old.id,
        item=item.id,
        credential=credential.id,
        reviewer=workspace.other_user.id,
        key=key,
        decision=uuid4(),
        issued=now,
        due=next_run_at(CRON, "UTC", after=now),
    )


async def _one(db, query):
    rows = (
        await db.scalars(query.limit(2).execution_options(populate_existing=True).with_for_update(nowait=True))
    ).all()
    require(len(rows) == 1)
    return rows[0]


async def _inventory(db, f):
    # Bounded, same-cluster row witnesses. Also hash contents so two edits in
    # the same transaction cannot hide behind equal xmin. Never export raw rows.
    fields = [await db.scalar(text("SELECT current_database()"))]
    for table in ("sources", "collection_seen", "collected_items", "ai_analytics", "collection_candidates"):
        column = "id" if table == "sources" else "source_id"
        rows = (
            await db.execute(
                text(
                    f"SELECT tableoid::oid, id, xmin::text, sha256(convert_to(to_jsonb(r)::text,'UTF8')) "
                    f"FROM t12_drill.{table} r WHERE tenant_id=:tenant AND {column}=:sid "
                    "ORDER BY id LIMIT 3 FOR SHARE NOWAIT"
                ),
                dict(tenant=f.tenant, sid=f.source),
            )
        ).all()
        require(len(rows) == int(table in {"sources", "collection_seen", "collected_items"}))
        fields.append([table, [tuple(row) for row in rows]])
    return fields


async def _observe(db, f):
    # Reuse the production lock order and require the established negative
    # control. No other refusal is a license to try the private fixture.
    db.expire_all()
    try:
        await _locked(db, f.schedule)
    except LegacyMappingConflict as error:
        require(str(error) == "owned_source")
    else:
        raise Hold
    identity = await task_service._actor(db, ActionType.UPDATE, member_channel="web")
    tenant, actor, _ = identity
    require(
        (tenant, actor) == (f.tenant, f.actor)
        and _permits(identity, "source", ActionType.VIEW)
        and _permits(identity, "plannertask", ActionType.UPDATE)
    )
    old = await _one(db, select(AgentTask).filter_by(id=f.schedule, tenant_id=tenant))
    alias = await _one(db, select(LegacyTaskId).filter_by(tenant_id=tenant, legacy_id=old.id, legacy_namespace="agent"))
    task = await task_service._task(db, alias.task_id, identity, lock=True)
    require(
        task.id == f.task
        and task.status == "todo"
        and not old.is_active
        and old.next_run_at is None
        and old.cron_expr == CRON
        and old.job_type == "collect"
    )
    source = await _one(db, select(Source).filter_by(tenant_id=tenant, owner_task_id=old.id))
    require(
        source.id == f.source
        and source.lane_private
        and not source.is_active
        and source.owner_card_id is None
        and source.owner_user_id is None
        and source.source_type == SourceType.SEARCH
    )
    await _one(db, select(Platform.id).filter_by(id=source.platform_id, platform_type=PlatformType.VK, is_active=True))
    link = await _one(db, select(agent_task_sources.c.agent_task_id).where(agent_task_sources.c.source_id == source.id))
    require(link == old.id)
    revision = await _one(db, select(TaskPlanRevision).filter_by(tenant_id=tenant, task_id=task.id))
    binding = await _one(
        db,
        select(TaskPlanBinding).where(or_(TaskPlanBinding.source_id == source.id, TaskPlanBinding.task_id == task.id)),
    )
    trigger = await _one(db, select(TaskTrigger).filter_by(tenant_id=tenant, task_id=task.id))
    require(
        binding.tenant_id == tenant
        and binding.task_id == task.id
        and binding.source_id == source.id
        and binding.kind == "social_source"
        and binding.name == "vk"
        and binding.revision == revision.revision == trigger.revision == 1
        and revision.scheduled_principal_id == trigger.principal_id == actor
        and not trigger.enabled
        and trigger.next_due_at is None
        and trigger.timezone_name == "UTC"
        and trigger.cron_expression == CRON
    )
    c = await _one(
        db,
        select(UserCredential).filter_by(
            id=f.credential, platform="vk", kind="user_token", is_active=True, user_id=actor
        ),
    )
    require(c.vk_search_epoch is not None and c.meta == {"user_id": 91, "app_id": 63} and c.expires_at is not None)
    expected, raw = _plan(source.id, c.id)
    require(expected == old.payload and decrypt_pii(revision.definition_encrypted) == raw)
    payer = await _one(db, select(TaskBillingPayer).filter_by(tenant_id=tenant, agent_task_id=old.id))
    account = await _one(db, select(PersonalBillingAccount).filter_by(user_id=actor, is_active=True))
    require(payer.payer_user_id == payer.consented_by_user_id == actor and account.configured_at is not None)
    pins = digest(
        await _inventory(db, f),
        alias.source_fingerprint,
        alias.access_fingerprint,
        alias.details,
        trigger.id,
        payer.id,
        payer.consent_version,
        payer.consented_at,
        account.id,
        account.configured_at,
        account.policy_version,
        account.daily_limit_usd,
    )
    grant = Grant(
        tenant,
        actor,
        c.id,
        c.vk_search_epoch,
        c.meta["user_id"],
        c.meta["app_id"],
        c.expires_at,
        tuple(sorted(METHODS)),
        (SCOPE,),
        tuple((m, SCOPE) for m in sorted(METHODS)),
    )
    return Review(
        f.decision,
        f.issued,
        f.issued + timedelta(hours=1),
        f.reviewer,
        task.id,
        task.version,
        revision.revision,
        binding.name,
        source.id,
        old.id,
        alias.legacy_namespace,
        alias.id,
        f.due,
        sha256(raw.encode()).hexdigest(),
        pins,
        grant,
    )


def _decision(review):
    g = review.grant
    return dict(
        decision_id=review.decision,
        tenant_id=g.tenant,
        task_id=review.task,
        revision=review.revision,
        binding_name=review.binding,
        source_id=review.source,
        principal_id=g.principal,
        reviewer_id=review.reviewer,
        credential_id=g.credential,
        credential_epoch=g.epoch,
        definition_sha256=review.definition,
        authority_sha256=review.authority,
        evidence_sha256=review.evidence,
        decided_at=review.issued,
        expires_at=review.expires,
        contract_version=1,
    )


@pytest.fixture
async def case(drill, workspace, vk_sources):
    with workspace.scope():
        f = await _seed(workspace, vk_sources[0])
        witnesses = Witnesses(f.reviewer, f.actor)
        async with async_session_maker() as db:
            await db.execute(text("SET LOCAL lock_timeout = '2s'"))
            await db.execute(text("SET LOCAL statement_timeout = '5s'"))
            review = await _observe(db, f)
            consent = witnesses.consent(review)
            db.add(VKSearchConsentDraft(**_decision(review)))
            await db.flush()
            # Socket-bound, transaction-local test witness only. No persistent
            # DDL, real poller, direct owner move, worker dispatch or charge.
            await db.execute(
                text(
                    """
                CREATE TEMP TABLE c8 (
                    decision uuid PRIMARY KEY, phase text NOT NULL, owner_kind text NOT NULL, owner_id int NOT NULL,
                    due timestamptz NOT NULL, settled text, CHECK (owner_kind IN ('agent', 'task')),
                    CHECK ((phase = 'CANDIDATE' AND owner_kind='task') OR
                           (phase IN ('PREPARED','OLD_STOPPED','REVERSED') AND owner_kind='agent'))
                ) ON COMMIT DROP"""
                )
            )
            await db.execute(
                text("INSERT INTO pg_temp.c8 VALUES (:id,'PREPARED','agent',:owner,:due,NULL)"),
                dict(id=f.decision, owner=f.schedule, due=f.due),
            )
            yield SimpleNamespace(
                db=db, f=f, review=review, consent=consent, witnesses=witnesses, keys=witnesses.keys, now=f.issued
            )
            # Roll back even the successful simulated switch. The committed
            # input fixtures are cleaned by the T85/T03 teardown.
            await db.rollback()


async def _state(case):
    f, db = case.f, case.db
    state = (
        await db.execute(text("SELECT * FROM pg_temp.c8 WHERE decision=:id FOR UPDATE NOWAIT"), {"id": f.decision})
    ).one()
    require(
        (state.owner_kind, state.owner_id)
        == (("task", f.task) if state.phase == "CANDIDATE" else ("agent", f.schedule))
    )
    return state


async def _fresh(case):
    db, f = case.db, case.f
    observed = await _observe(db, f)
    current = await _one(db, select(VKSearchConsentDraft).filter_by(tenant_id=f.tenant, task_id=f.task))
    require(
        current.withdrawn_at is None
        and all(getattr(current, key) == value for key, value in _decision(observed).items())
    )
    return observed


async def _read(case, boundary):
    observed = await _fresh(case)
    state = await _state(case)
    source = case.keys.read(
        observed, case.consent, actor=case.f.actor, now=case.now, phase=state.phase, boundary=boundary
    )
    # The only positive fetch is the identity of the one synthetic prior item.
    return await _one(case.db, select(CollectedItem.id).filter_by(tenant_id=observed.grant.tenant, source_id=source))


async def _settlement(case, state):
    db, f = case.db, case.f

    # This isolated tenant has zero or one Job and Run. Reject even an
    # unrelated outstanding intent; never guess which job produced a row.
    async def rows(model):
        return (
            await db.scalars(
                select(model)
                .filter_by(tenant_id=f.tenant)
                .order_by(model.id)
                .limit(2)
                .execution_options(populate_existing=True)
                .with_for_update(nowait=True)
            )
        ).all()

    jobs, runs = await rows(Job), await rows(TaskRun)
    if not jobs and not runs:
        require(state.settled is None and state.due == f.due)
        return None
    require(len(jobs) == len(runs) == 1)
    job, run = jobs[0], runs[0]
    trigger = await _one(db, select(TaskTrigger).filter_by(tenant_id=f.tenant, task_id=f.task))
    require(
        run.task_id == f.task
        and run.trigger_id == trigger.id
        and run.revision == trigger.revision
        and run.occurrence_at == run.effective_at == f.due
        and job.id == run.job_id
        and job.task_run_id == run.id
        and job.agent_task_id is None
        and job.initiated_by_user_id == run.principal_id == run.payer_user_id == f.actor
        and job.status == run.status == "done"
        and job.job_type == CANONICAL_JOB_TYPE
        and job.error is None
        and job.result == {"status": "done", "coverage": "complete"}
        and _complete_read(run.result, [f.source])
        and state.due == next_run_at(CRON, "UTC", after=f.due)
    )
    await _lock_receipt_history(db, f.tenant, run.result)
    receipt = digest("fixture/no-charge", f.decision, run.id, job.id, run.fingerprint, run.result, job.result)
    require(state.settled == receipt)
    return receipt


async def _move(case, signatures, *, interrupt=False):
    db, f = case.db, case.f
    async with db.begin_nested():
        observed = await _fresh(case)
        state = await _state(case)
        receipt = await _settlement(case, state)
        path = case.keys.handoff(
            observed,
            case.consent,
            actor=f.actor,
            now=case.now,
            phase=state.phase,
            cursor=state.due,
            receipt=receipt,
            signatures=signatures,
        )
        previous = state.phase
        for phase in path:
            kind, owner = ("task", f.task) if phase == "CANDIDATE" else ("agent", f.schedule)
            changed = await db.execute(
                text(
                    """
                UPDATE pg_temp.c8 SET phase=:phase, owner_kind=:kind, owner_id=:owner
                WHERE decision=:id AND phase=:previous AND due=:due RETURNING decision
            """
                ),
                dict(phase=phase, kind=kind, owner=owner, id=f.decision, previous=previous, due=state.due),
            )
            require(changed.scalar_one_or_none() == f.decision)
            require((await _state(case)).phase == phase)
            require(await _fresh(case) == observed)
            require(
                await db.scalar(
                    select(Source.id).where(Source.id == f.source, Source.available_for_task_binding(f.tenant))
                )
                is None
            )
            if interrupt:
                raise InterruptedError
            previous = phase
        return previous


async def _settle_once(case):
    f, db = case.f, case.db
    # Pre-seed one deduplicated, fully settled read; no simulated charge or new item.
    case.now = f.due
    item = await _read(case, "scheduled")
    trigger = await _one(db, select(TaskTrigger).filter_by(tenant_id=f.tenant, task_id=f.task))
    result = {
        "coverage": "complete",
        "steps": {
            "read_posts": {
                "status": "done",
                "count": 1,
                "sources": [
                    {"source_id": f.source, "staged_items": 0},
                    {"source_id": f.source, "status": "done", "count": 1},
                ],
            }
        },
        "artifacts": {"read_posts": [{"kind": "collected", "id": item, "source_ids": [f.source]}]},
    }
    run = TaskRun(
        **f.key,
        trigger_id=trigger.id,
        occurrence_at=f.due,
        effective_at=f.due,
        principal_id=f.actor,
        payer_user_id=f.actor,
        status="done",
        fingerprint=digest(f.decision, f.due),
        admitted_inputs_encrypted=encrypt_pii("{}"),
        result=result,
    )
    db.add(run)
    await db.flush()
    job = Job(
        tenant_id=f.tenant,
        task_run_id=run.id,
        initiated_by_user_id=f.actor,
        job_type=CANONICAL_JOB_TYPE,
        status="done",
        run_at=f.due,
        finished_at=f.due,
        result={"status": "done", "coverage": "complete"},
    )
    db.add(job)
    await db.flush()
    run.job_id = job.id
    await db.flush()
    due = next_run_at(CRON, "UTC", after=f.due)
    receipt = digest("fixture/no-charge", f.decision, run.id, job.id, run.fingerprint, run.result, job.result)
    changed = await db.execute(
        text(
            "UPDATE pg_temp.c8 SET settled=:receipt, due=:due WHERE decision=:id "
            "AND phase='CANDIDATE' AND due=:first AND settled IS NULL RETURNING decision"
        ),
        dict(receipt=receipt, due=due, id=f.decision, first=f.due),
    )
    require(changed.scalar_one_or_none() == f.decision)
    return due, receipt, job.id


async def test_exact_private_witness_does_not_authorize_ordinary_admission_or_fk_move(case):
    db, f = case.db, case.f
    assert await _read(case, "publish") == f.item
    with pytest.raises(Hold):
        await _read(case, "manual")
    with pytest.raises(IntegrityError, match="source lane cannot be reassigned"):
        async with db.begin_nested():
            await db.execute(update(Source).filter_by(id=f.source).values(owner_task_id=None, owner_card_id=f.task))
    forward = case.witnesses.approve(case.review, "PREPARED", f.due)
    assert await _move(case, forward) == "CANDIDATE"
    for boundary in sorted(READS):
        assert await _read(case, boundary) == f.item
    identity = await task_service._actor(db, ActionType.VIEW)
    binding = Binding(
        name="vk",
        capability="vk.posts.read",
        resource_id=f.source,
        vk_access={"mode": "user", "credential_id": f.credential},
    )
    assert await _resolve(db, identity, binding.capability, binding.selection()) == ResolutionIssue.UNAVAILABLE
    with pytest.raises(ExecutionPlanError, match="plan_revision_unavailable"):
        await execution_plan_service.load_for_admission(f.task, 1, session=db)
    with pytest.raises(Hold):
        await _move(case, forward)


async def test_contention_interruption_reverse_before_due_and_no_replay(case):
    f = case.f
    forward = case.witnesses.approve(case.review, "PREPARED", f.due)
    async with async_session_maker() as second:
        with pytest.raises(DBAPIError) as busy:
            await second.scalar(select(Source.id).filter_by(id=f.source).with_for_update(nowait=True))
        assert busy.value.orig.sqlstate == "55P03"
    with pytest.raises(InterruptedError):
        await _move(case, forward, interrupt=True)
    assert (await _state(case)).phase == "PREPARED"
    assert await _move(case, forward) == "CANDIDATE"
    reverse = case.witnesses.approve(case.review, "CANDIDATE", f.due)
    assert await _move(case, reverse) == "REVERSED"
    state = await _state(case)
    assert state.owner_id == f.schedule and state.due == f.due and await _fresh(case) == case.review
    for sig in (forward, reverse):
        with pytest.raises(Hold):
            await _move(case, sig)
    with pytest.raises(Hold):
        await _read(case, "replay")


async def test_settled_reversal_requires_the_exact_job_two_part_receipt_and_next_cursor(case):
    f, db = case.f, case.db
    await _move(case, case.witnesses.approve(case.review, "PREPARED", f.due))
    due, receipt, job = await _settle_once(case)
    reverse = case.witnesses.approve(case.review, "CANDIDATE", due, receipt)
    with pytest.raises(Hold):
        await _move(case, case.witnesses.approve(case.review, "CANDIDATE", f.due))
    for mutation in (
        update(Job).filter_by(id=job).values(status="running"),
        update(TaskRun).filter_by(job_id=job).values(result={"coverage": "complete"}),
        text("UPDATE pg_temp.c8 SET due=due + interval '1 minute'"),
        update(CollectedItem).filter_by(id=f.item).values(content_hash="d" * 64),
    ):
        with pytest.raises(Hold):
            async with db.begin_nested():
                await db.execute(mutation)
                await _move(case, reverse)
    assert await _move(case, reverse) == "REVERSED"
    state = await _state(case)
    assert state.due == due and await _settlement(case, state) == receipt and await _fresh(case) == case.review


async def test_revocation_rotation_withdrawal_and_ambiguous_ownership_fail_closed(case, workspace):
    db, f = case.db, case.f
    await _move(case, case.witnesses.approve(case.review, "PREPARED", f.due))
    with workspace.scope(1), pytest.raises(Hold):
        await _read(case, "replay")
    for mutation in (
        update(Source).filter_by(id=f.source).values(owner_task_id=None),
        update(UserCredential).filter_by(id=f.credential).values(is_active=False),
        update(UserCredential).filter_by(id=f.credential).values(label="new epoch"),
        update(VKSearchConsentDraft).filter_by(decision_id=f.decision).values(withdrawn_at=f.issued),
        update(PersonalBillingAccount).filter_by(user_id=f.actor).values(is_active=False),
        update(TaskPlanRevision).filter_by(**f.key).values(definition_encrypted=encrypt_pii("{}")),
        update(TaskTrigger).filter_by(**f.key).values(enabled=True, next_due_at=f.due),
    ):
        with pytest.raises(Hold):
            async with db.begin_nested():
                await db.execute(mutation)
                await _read(case, "result")
    with pytest.raises(Hold):
        async with db.begin_nested():
            db.add(LegacyTaskId(tenant_id=f.tenant, task_id=f.task, legacy_namespace="reminder", legacy_id=f.schedule))
            await db.flush()
            await _read(case, "replay")
