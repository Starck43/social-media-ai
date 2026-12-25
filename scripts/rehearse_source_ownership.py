"""Advisory T96.C evidence for one synthetic private VK search. No switch or grant."""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from re import fullmatch

from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import Platform, Source
from app.models.billing.billing import PersonalBillingAccount, TaskBillingPayer
from app.models.managers.job_manager import JobManager
from app.models.planner import LegacyTaskId, TaskPlanBinding, TaskPlanRevision
from app.services.collection.planner import query_source_spec
from app.services.collection.source_deletion import schedule_link_table
from app.services.planner.canonical_tasks import task_service
from app.services.planner.legacy_migration import LegacyMappingConflict, fingerprint
from app.services.social.vk_connections import VKConnectionDenied, check_canonical_read_access
from app.services.social.vk_task_access import plan_required_methods
from app.services.task_execution_plans import _binding_vk_required_methods, _permits
from app.services.task_plans import parse_task_plan
from app.tasks.cron import next_run_at
from app.types import ActionType, PlatformType, SourceType
from scripts.backfill_legacy_tasks import _canonical_values_from_agent
from scripts.rehearse_collect_handoff import _locked, _plan, _require
from scripts.rehearse_task_fence import _check_target


@dataclass(frozen=True)
class LaneEvidence:
    tenant_id: int
    principal_id: int
    alias_id: int
    schedule_id: int
    task_id: int
    task_version: int
    source_id: int
    billing_consent_id: int
    billing_version: int
    due: datetime
    snapshot_digest: str

    def __post_init__(self):
        ids = (
            self.tenant_id,
            self.principal_id,
            self.alias_id,
            self.schedule_id,
            self.task_id,
            self.task_version,
            self.source_id,
            self.billing_consent_id,
            self.billing_version,
        )
        if (
            any(type(i) is not int or i <= 0 for i in ids)
            or not isinstance(self.due, datetime)
            or self.due.utcoffset() is None
            or not isinstance(self.snapshot_digest, str)
            or not fullmatch("[0-9a-f]{64}", self.snapshot_digest)
        ):
            raise ValueError("invalid_evidence")

    @property
    def digest(self):
        return fingerprint({"contract": "0176/agent/private-vk-search/v1", **asdict(self)})

    def hold(self, reviewed_digest=None):
        if reviewed_digest is not None and reviewed_digest != self.digest:
            return {"status": "hold", "reason": "evidence_drift"}
        return {"status": "hold", "reason": "private_resolver_required", "digest": self.digest}


async def _snapshot(db, tenant, source, alias, consent, account, methods):
    # xmin is only a same-cluster, short-lived drift signal. Do not fetch payloads,
    # export individual row hashes, or treat this as portable historical proof.
    # Each table is bounded separately, but all five pin sets must use one
    # statement snapshot. READ COMMITTED does not pin subsequent statements.
    pins = {
        name: []
        for name in ("social_sources", "collection_seen", "collected_items", "ai_analytics", "collection_candidates")
    }
    branches = []
    for table in pins:
        column = "id" if table == "social_sources" else "source_id"
        branches.append(
            f"(SELECT '{table}' AS kind, tableoid::oid, id, xmin::text FROM t12_drill.{table} "
            f"WHERE tenant_id=:tenant AND {column}=:source ORDER BY id LIMIT 257)"
        )
    query = text("SELECT * FROM (" + " UNION ALL ".join(branches) + ") AS history ORDER BY kind, id")
    for kind, relation, row_id, version in await db.execute(query, {"tenant": tenant, "source": source.id}):
        _require(len(pins[kind]) < 256, "history_bound")
        pins[kind].append((relation, row_id, version))
    _require(len(pins["social_sources"]) == 1, "ownership_drift")
    return fingerprint(
        {
            "rows": pins,
            "db": await db.scalar(text("SELECT current_database()")),
            "legacy": alias.source_fingerprint,
            "access": alias.access_fingerprint,
            "account": (
                account.id,
                account.policy_version,
                account.configured_at,
                account.daily_limit_usd,
                consent.consented_at,
            ),
            "vk": (
                source.platform_id,
                "vk.posts.read",
                "api",
                sorted(methods),
                sorted(settings.VK_SERVICE_METHOD_GRANTS),
                settings.VK_SERVICE_METHOD_SCOPES,
                sorted(settings.VK_SERVICE_GRANTED_SCOPES or []),
            ),
        }
    )


async def inspect_lane(schedule_id, *, source_id, expected_task_id, expected_version, expected_fingerprint):
    """Return observation pins, or refuse. Session exit always discards all locks.

    No CLI, approved-action or write path. Requires a drained, disposable cluster.
    Billing consent is not private-read consent. Service keys have no versioned
    grant here; even identical evidence must stay on hold.
    """
    ids = (schedule_id, source_id, expected_task_id, expected_version)
    _require(all(type(value) is int and value > 0 for value in ids), "invalid_identity")

    async def observe(db):
        await _check_target(db)
        _require(
            (await db.scalars(text("SELECT version_num FROM t12_drill.alembic_version"))).all() == ["0176"],
            "0176_required",
        )
        # Require the established owner/standalone/mapping/no-job checks and the
        # exact shared-handoff refusal. Never continue to the shared candidate.
        try:
            await _locked(db, schedule_id)
        except LegacyMappingConflict as exc:
            if str(exc) != "owned_source":
                raise
        else:
            raise LegacyMappingConflict("private_source_required")
        identity = await task_service._actor(db, ActionType.UPDATE, member_channel="web")
        tenant, actor, _ = identity
        if not _permits(identity, "source", ActionType.VIEW) or not _permits(
            identity, "plannertask", ActionType.UPDATE
        ):
            raise PermissionError("source_denied")
        alias = await db.scalar(
            select(LegacyTaskId).filter_by(tenant_id=tenant, legacy_namespace="agent", legacy_id=schedule_id)
        )
        schedule = await JobManager._schedule_model(db)
        row = await db.scalar(select(schedule).filter_by(tenant_id=tenant, id=schedule_id))
        task = await task_service._task(db, alias.task_id, identity)
        _require(
            task.id == expected_task_id
            and task.version == expected_version
            and alias.source_fingerprint == expected_fingerprint
            and alias.details.get("source_ids") == [source_id]
            and "execution_owner" not in alias.details
            and row.is_active
            and task.recurrence_source == "legacy_agent"
            and task.paused_at is None
            and task.status == "todo"
            and task.series_id == task.id,
            "mapping_drift",
        )
        defaults = _canonical_values_from_agent(row, actor)
        _require(
            all(getattr(task, key) == value for key, value in defaults.items() if key not in {"version", "series_id"}),
            "mirror_drift",
        )
        plan = _plan(row, [source_id])
        _require(
            next_run_at(row.cron_expr, plan.trigger.timezone, after=datetime.now(timezone.utc)) == row.next_run_at,
            "cursor_drift",
        )
        owners = (
            await db.scalars(
                select(Source)
                .filter_by(tenant_id=tenant, owner_task_id=schedule_id)
                .order_by(Source.id)
                .limit(2)
                .with_for_update(read=True, nowait=True)
            )
        ).all()
        _require(len(owners) == 1 and owners[0].id == source_id, "ownership_drift")
        source = owners[0]
        _require(
            source.lane_private
            and source.is_active
            and source.owner_card_id is None
            and source.owner_user_id is None
            and source.source_type == SourceType.SEARCH
            and isinstance(source.params, dict)
            and isinstance(source.params.get("query"), str)
            and source.params["query"].strip()
            and await db.scalar(
                select(Platform.id).filter_by(id=source.platform_id, is_active=True, platform_type=PlatformType.VK)
            ),
            "unsupported_source",
        )
        # A generated slug is a consistency check only after the FK and mapping checks.
        spec = query_source_spec(task_id=schedule_id, platform="vk", query=source.params["query"])
        _require(source.params == spec.params and source.external_id == spec.external_id, "spec_drift")
        links = schedule_link_table(schedule).c
        for dependency in (
            select(links.agent_task_id).where(links.source_id == source_id, links.agent_task_id != schedule_id),
            select(TaskPlanRevision.revision).filter_by(tenant_id=tenant, task_id=task.id),
            select(TaskPlanBinding.task_id).filter_by(tenant_id=tenant, source_id=source_id),
        ):
            _require(not await db.scalar(dependency.exists().select()), "other_binding")
        consent = await db.scalar(
            select(TaskBillingPayer)
            .filter_by(tenant_id=tenant, agent_task_id=schedule_id)
            .order_by(TaskBillingPayer.consent_version.desc())
            .limit(1)
        )
        account = await db.scalar(select(PersonalBillingAccount).filter_by(user_id=actor, is_active=True))
        _require(
            settings.PERSONAL_BILLING_ENABLED
            and consent is not None
            and consent.payer_user_id == consent.consented_by_user_id == actor
            and account is not None
            and account.configured_at is not None,
            "payer_unavailable",
        )
        methods = (
            plan_required_methods(plan.social_plan) | _binding_vk_required_methods(plan)["vk"] | {"newsfeed.search"}
        )
        _require(methods.issubset(settings.VK_SERVICE_METHOD_GRANTS or ()), "grant_unavailable")
        # _plan accepts only service mode, never a personal OAuth refresh.
        try:
            access = await check_canonical_read_access(
                parse_task_plan(plan.social_plan).vk_access, tenant_id=tenant, actor_id=actor, required_methods=methods
            )
        except VKConnectionDenied:
            raise LegacyMappingConflict("grant_unavailable") from None
        _require(access.allowed, "grant_unavailable")
        return LaneEvidence(
            tenant,
            actor,
            alias.id,
            schedule_id,
            task.id,
            task.version,
            source_id,
            consent.id,
            consent.consent_version,
            row.next_run_at,
            await _snapshot(db, tenant, source, alias, consent, account, methods),
        )

    # PostgreSQL READ ONLY forbids the production row locks. Do not write or
    # commit. The admission gate needs a fresh snapshot after lock waits.
    async with async_session_maker(autoflush=False) as db:
        try:
            await db.connection(execution_options={"isolation_level": "READ COMMITTED"})
            await db.execute(text("SET LOCAL lock_timeout='2s'"))
            await db.execute(text("SET LOCAL statement_timeout='5s'"))
            first = await observe(db)
            # Locks survive expiration. Re-check the shared refusal, unpinned
            # dependencies, payer and access, not just cached ORM identities.
            db.expire_all()
            current = await observe(db)
            _require(first == current, "evidence_drift")
            return current
        finally:
            await db.rollback()
