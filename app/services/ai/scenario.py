import json
import logging
import re
from collections.abc import Iterable
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select

from app.core.tenant_context import current_tenant_id
from app.models import AgentScenario
from app.models.managers.job_manager import JobManager, valid_job_key
from app.types import AgentActionType

logger = logging.getLogger(__name__)

_COPY_SUFFIX_RE = re.compile(r"\s*\(копия(?:\s+\d+)?\)\s*$", re.IGNORECASE)


def next_copy_name(source_name: str, existing_names: Iterable[str] = ()) -> str:
    """Return a unique numbered Russian copy title like 'Название (копия 1)'."""
    raw = (source_name or "").strip() or "Сценарий"
    base = _COPY_SUFFIX_RE.sub("", raw).strip() or raw
    taken = {(name or "").strip().casefold() for name in existing_names if name}
    idx = 1
    while True:
        suffix = f" (копия {idx})"
        candidate = f"{base[: 255 - len(suffix)].rstrip()}{suffix}"
        if candidate.casefold() not in taken:
            return candidate
        idx += 1


def _detach_scenario_from_plan(plan: Any, scenario_id: int) -> tuple[bool, Any | None]:
    """Strip steps bound to a deleted scenario from a canonical ExecutionPlan.

    Returns `(referenced, detached_plan)`:
    - `referenced=False` when the plan does not reference `scenario_id`.
    - `referenced=True, detached_plan=ExecutionPlan` when a valid collect-only /
      non-LLM revision can be published with `scenario_id` removed.
    - `referenced=True, detached_plan=None` when removing bound steps leaves no
      runnable steps (caller still pauses the task and disables its trigger).
    """
    from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan

    bound_steps = {step.name for step in plan.steps if step.scenario_id == scenario_id}
    social_refs = isinstance(plan.social_plan, dict) and plan.social_plan.get("scenario_id") == scenario_id
    if not bound_steps and not social_refs:
        return False, None

    dropped = set(bound_steps)
    changed = True
    while changed:
        changed = False
        for step in plan.steps:
            if step.name in dropped:
                continue
            upstream = {name for names in (step.inputs or {}).values() for name in names}
            if upstream & dropped:
                dropped.add(step.name)
                changed = True

    plan_data = plan.model_dump(mode="json")
    remaining_steps = [step for step in plan_data.get("steps", []) if step.get("name") not in dropped]
    if not remaining_steps:
        return True, None

    social_plan = plan_data.get("social_plan")
    if isinstance(social_plan, dict) and (social_plan.get("scenario_id") == scenario_id or bound_steps):
        social_plan = dict(social_plan)
        social_plan["version"] = 1
        social_plan.pop("scenario_id", None)
        social_plan.pop("pipeline", None)
        social_plan.pop("digest", None)
        plan_data["social_plan"] = social_plan
        for step in remaining_steps:
            if step.get("operation") == "social.cached":
                step["operation"] = "social.collect"

    used_bindings = {b for step in remaining_steps for b in (step.get("bindings") or ())}
    plan_data["steps"] = remaining_steps
    plan_data["bindings"] = [b for b in plan_data.get("bindings", []) if b.get("name") in used_bindings]

    try:
        detached = parse_execution_plan(json.dumps(plan_data, ensure_ascii=False, separators=(",", ":")))
    except ExecutionPlanError:
        logger.warning("Could not build detached execution plan for deleted scenario %s", scenario_id, exc_info=True)
        return True, None
    return True, detached


class PlanLimitError(Exception):
    """A workspace tier has no room for what was asked for.

    Raised by services that enforce `tenants.plan` quotas, so a REST layer can
    answer 403 with the message a reader can act on rather than letting a quota
    breach surface as an opaque 500.
    """


async def _scenario_limit_reason() -> Optional[str]:
    """Why another scenario cannot be created in the ambient workspace, or None.

    Reads the ambient tenant scope rather than a passed-in row: every caller of
    `ScenarioService` already runs inside the workspace it is writing to, and
    resolving it from one place keeps the service free of a tenant parameter it
    would only forward.
    """
    from app.models.managers.tenant_manager import tenants
    from app.services.tenancy.limits import check_scenario_limit

    tenant_id = current_tenant_id()
    if tenant_id is None:
        # No workspace in scope means an operator-level call outside a tenant
        # (seeding, tests). Refusing there would break setup, not protect a
        # quota that is not being consumed.
        return None
    tenant = await tenants.get(id=tenant_id)
    if tenant is None:
        return None
    return await check_scenario_limit(tenant)


def build_output_schema(analysis_types: Optional[list[str]] = None, scope: Optional[dict] = None) -> dict:
    """Generate a JSON Schema for structured LLM output from analysis_types.

    Used lazily at runtime: when a scenario has no explicit output_schema, it is
    derived from the configured analysis types so the LLM returns a parseable
    shape. The field contract itself lives in `JSONSchemaBuilder` — this only
    asks it for the same schema the prompt renders, so the stored contract and
    the instruction cannot drift apart.

    `scope` is the scenario's, so the placeholders in the descriptions resolve to
    this scenario's configured vocabularies rather than the defaults.
    """
    from app.services.ai.json_schema_builder import JSONSchemaBuilder

    return JSONSchemaBuilder.build_json_schema(analysis_types or [], scope or {})


class ScenarioPromptBuilder:
    """
    Helper class for building AI prompts from scenario configuration.

    This class handles:
    — Variable substitution in prompt templates
    — Merging scenario scope with default parameters
    — Building complete prompts ready for LLM consumption
    """

    @staticmethod
    def build_prompt(scenario: AgentScenario, context: dict) -> str:
        """
        Build AI prompt from a scenario with runtime context injection.

        Args:
            scenario: AgentScenario instance with analysis_types and scope
            context: Runtime context (platform, source_type, content, etc.)

        Returns:
            Complete prompt ready for LLM
        """
        from app.core.analysis_constants import merge_with_defaults

        prompt_template = scenario.ai_prompt or ""
        if not prompt_template:
            logger.warning(f"Scenario {scenario.id} has no ai_prompt defined")
            return ""

        # Merge scope with defaults for selected analysis types
        config = merge_with_defaults(scenario.analysis_types, scenario.scope or {})

        # Build complete variables dict
        variables = {
            # System variables
            "platform": str(context.get("platform", "")),
            "source_type": str(context.get("source_type", "")),
            "total_posts": str(context.get("total_posts", 0)),
            "date_range": str(context.get("date_range", {})),
            "content": str(context.get("content", "")),
            # Analysis types
            "analysis_types": ", ".join(scenario.analysis_types) if scenario.analysis_types else "",
        }

        # Add flattened config for template access (e.g., {sentiment_config.categories})
        # Convert nested dicts to dot-notation accessible format
        for key, value in config.items():
            if isinstance(value, dict):
                # Add the whole dict as string
                variables[key] = str(value)
                # Also add individual nested keys for access like {sentiment_config.categories}
                for nested_key, nested_value in value.items():
                    # Convert lists/dicts to comma-separated strings or JSON
                    if isinstance(nested_value, (list, tuple)):
                        formatted_value = ", ".join(str(v) for v in nested_value)
                    elif isinstance(nested_value, dict):
                        formatted_value = str(nested_value)
                    else:
                        formatted_value = str(nested_value)
                    variables[f"{key}.{nested_key}"] = formatted_value
            else:
                variables[key] = str(value)

        # Safe template formatting with fallback
        try:
            prompt = prompt_template.format(**variables)
        except (KeyError, ValueError) as e:
            logger.warning(f"Template formatting issue in scenario {scenario.id}: {e}. Using fallback.")
            # Fallback: manual replacement
            prompt = prompt_template
            for key, value in variables.items():
                # Replace both {key} and {key.nested}
                prompt = prompt.replace(f"{{{key}}}", str(value))

        return prompt

    @staticmethod
    def build_analysis_instructions(analysis_types: list[str], config: dict) -> str:
        """Build human-readable analysis instructions from a config."""
        instructions = []
        config = config or {}

        for at_name in analysis_types:
            cfg = config.get(at_name, {})
            if at_name == "sentiment":
                categories = cfg.get("categories", [])
                instructions.append(f"Sentiment analysis: {', '.join(categories)}")
            elif at_name == "trends":
                min_mentions = cfg.get("min_mentions", 5)
                instructions.append(f"Trends detection (min {min_mentions} mentions)")
            elif at_name == "engagement":
                metrics = cfg.get("metrics", [])
                instructions.append(f"Engagement analysis: {', '.join(metrics)}")
            elif at_name == "keywords":
                keywords = cfg.get("keywords", [])
                if keywords:
                    instructions.append(f"Keywords tracking: {', '.join(keywords[:5])}")
                else:
                    instructions.append("Keywords extraction")
            elif at_name == "topics":
                max_topics = cfg.get("max_topics", 5)
                instructions.append(f"Topics identification (top {max_topics})")
            elif at_name == "toxicity":
                threshold = cfg.get("threshold", 0.7)
                instructions.append(f"Toxicity detection (threshold: {threshold})")
            elif at_name == "demographics":
                instructions.append("Demographics analysis")

        return "; ".join(instructions) if instructions else "General analysis"


async def _scenario_schedule_model(session):
    """A parked schedule still owns its pin until the scenario FK is gone."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from app.core.config import settings
    from app.tasks.schedule_storage import ScheduleRetired

    try:
        return await JobManager._schedule_model(session)
    except ScheduleRetired:
        if settings.DB_SCHEMA != "t12_drill":
            return None

    if await session.scalar(text("SELECT to_regnamespace('t101_hold') IS NOT NULL")):
        # A successful savepoint leaves the lock in the caller's transaction.
        # A concurrent rename must not abort that transaction on LOCK TABLE.
        try:
            async with session.begin_nested():
                await session.execute(text("LOCK TABLE t101_hold.agent_tasks IN ACCESS SHARE MODE"))
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) not in ("42P01", "3F000"):
                raise
            raise RuntimeError("scenario guard missing") from exc
        # A lookalike table can carry the same CHECK. Follow the jobs FK to
        # the original store and verify that its scenario FK uses the sealed column.
        if not await session.scalar(text("""
            SELECT EXISTS (
                SELECT FROM pg_constraint seal
                JOIN pg_constraint job ON job.confrelid = seal.conrelid
                JOIN pg_constraint pin ON pin.conrelid = seal.conrelid AND pin.conkey = seal.conkey
                WHERE seal.conrelid = 't101_hold.agent_tasks'::regclass
                  AND seal.conname = 't101_no_scenario' AND seal.contype = 'c' AND seal.convalidated
                  AND pg_get_expr(seal.conbin, seal.conrelid) = '(agent_scenario_id IS NULL)'
                  AND job.conrelid = 't12_drill.jobs'::regclass AND job.conname = 'fk_jobs_agent_task'
                  AND job.contype = 'f' AND job.convalidated
                  AND job.conkey = ARRAY(SELECT attnum FROM pg_attribute
                      WHERE attrelid = job.conrelid AND attname = 'agent_task_id' AND NOT attisdropped)
                  AND pin.confrelid = 't12_drill.agent_scenarios'::regclass AND pin.contype = 'f'
                  AND pin.convalidated AND pin.confdeltype = 'n'
            )
        """)):
            raise RuntimeError("scenario guard missing")
    else:
        # Foreign keys survive a rename of both their schema and constraint.
        # Require the full physical removal proof outside the known parking area.
        from app.tasks.maintenance import check_guards

        try:
            if await check_guards(session, allow_parked=False):
                raise RuntimeError("unexpected schedule storage")
        except RuntimeError as exc:
            raise RuntimeError("scenario guard missing") from exc
    return None


def _selected_workspace(tenant_id: int) -> bool:
    selected = current_tenant_id()
    return valid_job_key(selected) and type(tenant_id) is int and tenant_id == selected


async def linked_source_scenario(source_id: int, tenant_id: int, *, session=None) -> AgentScenario | None:
    """A taskless run inherits a pin only when all active explicit pins agree.

    Include paused schedules as before. Native task plans are private to their
    runs and never supply a shared source default.
    """
    if not _selected_workspace(tenant_id) or not valid_job_key(source_id):
        return None

    from app.core.database import async_session_maker
    from app.models import Source

    async with nullcontext(session) if session is not None else async_session_maker() as db:
        schedule = await _scenario_schedule_model(db)
        if schedule is None:
            return None
        pins = (
            select(schedule.agent_scenario_id)
            .join(schedule.sources)
            .where(schedule.tenant_id == tenant_id, Source.tenant_id == tenant_id, Source.id == source_id)
        )
        query = (
            AgentScenario.objects.filter(AgentScenario.id.in_(pins), session=db, tenant_id=tenant_id, is_active=True)
            .limit(2)
            .to_select()
            .execution_options(populate_existing=True)
        )
        scenarios = (await db.scalars(query)).all()
        return scenarios[0] if len(scenarios) == 1 else None


async def active_scenario_schedules(tenant_id: int, scenario_id: int | None):
    """Historical usage for callers with the separate schedule view grant."""
    if not _selected_workspace(tenant_id) or (scenario_id is not None and not valid_job_key(scenario_id)):
        return []

    from app.core.database import async_session_maker

    async with async_session_maker() as session:
        schedule = await _scenario_schedule_model(session)
        if schedule is None:
            return []
        pin = schedule.agent_scenario_id
        query = (
            select(schedule.id, schedule.name, pin)
            .where(
                schedule.tenant_id == tenant_id,
                schedule.is_active.is_(True),
                pin == scenario_id if scenario_id is not None else pin.is_not(None),
            )
            .order_by(schedule.name, schedule.id)
        )
        return (await session.execute(query)).all()


class ScenarioService:
    """Service for managing bot scenarios, and their application to sources."""

    async def create_scenario(
        self,
        name: str,
        description: Optional[str] = None,
        task_type: str = "social",
        thinking_effort: str = "medium",
        analysis_types: Optional[list[str]] = None,
        content_types: Optional[list[str]] = None,
        scope: Optional[dict] = None,
        ai_prompt: Optional[str] = None,
        base_prompt: Optional[str] = None,
        media_overrides: Optional[dict] = None,
        summary_prompt: Optional[str] = None,
        action_type: Optional[AgentActionType] = None,
        trigger_type: Optional[str] = None,
        trigger_config: Optional[dict] = None,
        max_tokens: Optional[int] = None,
        output_schema: Optional[dict] = None,
        is_active: bool = True,
        is_default: bool = False,
        analyze_type: Optional[str] = None,
        llm_strategy: Optional[str] = None,
        text_llm_model_id: Optional[int] = None,
        image_llm_model_id: Optional[int] = None,
        video_llm_model_id: Optional[int] = None,
        tenant_id: Optional[int] = None,
        session: Any = None,
    ) -> AgentScenario:
        """
        Create a new agent scenario.

        Args:
            name: Scenario name
            description: Scenario description
            analysis_types: List of analysis type names (e.g., [“sentiment”, “trends”])
            content_types: List of content type values (e.g., [“posts”, “comments”])
            scope: Configuration parameters for analysis (no analysis_types here!)
            ai_prompt: [Deprecated] Legacy single prompt, maps to base_prompt
            base_prompt: Core LLM instruction for analysis (media-agnostic)
            media_overrides: Per-media prompt overrides: {"image": "...", "video": "..."}
            summary_prompt: Custom prompt for the unified summary
            max_tokens: Max tokens for LLM responses
            output_schema: JSON Schema for structured output
            is_active: Whether scenario is active
            is_default: Whether this is the tenant's default scenario

        Returns:
            Created AgentScenario object

        Raises:
            PlanLimitError: the workspace tier has no room for another scenario.
        """
        # Tier check before the insert, so a refused scenario leaves no row. The
        # service is the single funnel every scenario creation passes through
        # (REST, admin, CLI), which is why the check lives here rather than in
        # one endpoint that the others would bypass.
        blocked = await _scenario_limit_reason()
        if blocked:
            raise PlanLimitError(blocked)

        from app.types import ScenarioTaskType, ThinkingEffort

        scenario = await AgentScenario.objects.create(
            name=name,
            description=description,
            task_type=ScenarioTaskType.normalize(task_type),
            thinking_effort=ThinkingEffort.normalize(thinking_effort),
            tenant_id=tenant_id,
            analysis_types=analysis_types or [],
            content_types=content_types or [],
            scope=scope or {},
            base_prompt=base_prompt or ai_prompt,
            media_overrides=media_overrides or {},
            summary_prompt=summary_prompt,
            max_tokens=max_tokens,
            output_schema=output_schema,
            is_active=is_active,
            is_default=is_default,
            llm_strategy=llm_strategy,
            text_llm_model_id=text_llm_model_id,
            image_llm_model_id=image_llm_model_id,
            video_llm_model_id=video_llm_model_id,
            **({"session": session} if session is not None else {}),
        )

        logger.info(
            f"Created scenario: {name} (ID: {scenario.id}), analysis: {analysis_types}, content: {content_types}"
        )
        return scenario

    async def get_scenario_by_id(self, scenario_id: int) -> Optional[AgentScenario]:
        """Get scenario by ID."""
        return await AgentScenario.objects.get(id=scenario_id)

    async def update_scenario(self, scenario_id: int, **updates) -> Optional[AgentScenario]:
        """Update a scenario while enforcing immutable `task_type` after creation."""
        if "task_type" in updates:
            from app.types import ScenarioTaskType

            existing = await AgentScenario.objects.get(id=scenario_id)
            if existing is None:
                logger.warning(f"Scenario {scenario_id} not found")
                return None
            current_tt = ScenarioTaskType.normalize(getattr(existing, "task_type", None))
            requested_tt = ScenarioTaskType.normalize(updates["task_type"])
            if requested_tt != current_tt:
                raise ValueError("Тип задачи нельзя изменить после создания сценария")
            updates = {k: v for k, v in updates.items() if k != "task_type"}
            if not updates:
                return existing

        scenario = await AgentScenario.objects.update_by_id(scenario_id, **updates)

        if scenario:
            logger.info(f"Updated bot scenario {scenario_id}")
        else:
            logger.warning(f"Scenario {scenario_id} not found")

        return scenario

    async def delete_scenario_safely(
        self,
        scenario_id: int,
        *,
        tenant_id: int | None = None,
        actor_user_id: int | None = None,
    ) -> dict[str, Any]:
        """Safely delete a scenario while pausing and detaching linked active tasks.

        Historical results (`AIAnalytics`, `CollectedItem`, `TaskRun`, prior
        `TaskPlanRevision`s) and the tasks themselves are preserved intact.
        """
        missing = {
            "deleted": False,
            "not_found": True,
            "paused_tasks": 0,
            "paused_legacy_tasks": 0,
            "detached_legacy_tasks": 0,
            "total_paused": 0,
        }
        if tenant_id is None:
            tenant_id = current_tenant_id()
        if (
            not _selected_workspace(tenant_id)
            or not valid_job_key(scenario_id)
            or (actor_user_id is not None and not valid_job_key(actor_user_id))
        ):
            return missing

        from sqlalchemy.orm import load_only

        from app.core.database import async_session_maker
        from app.core.pii import PIIError, decrypt_pii, encrypt_pii
        from app.models import TaskPlanRevision
        from app.models.planner import Task, TaskPlanBinding, TaskTrigger
        from app.services.execution_plan_contracts import ExecutionPlanError
        from app.services.task_chat import _latest_definition
        from app.services.task_execution_plans import _binding_values, _encode
        from app.services.workspace.task_hub import OPEN_STATUSES

        now = datetime.now(timezone.utc)
        async with async_session_maker() as session:
            query = select(AgentScenario).where(AgentScenario.id == scenario_id, AgentScenario.tenant_id == tenant_id)
            scenario = await session.scalar(query.with_for_update())
            if scenario is None:
                return missing

            sc_tenant_id = scenario.tenant_id
            schedule = await _scenario_schedule_model(session)
            if schedule is not None:
                # The FK would otherwise silently SET NULL outside the selected workspace.
                foreign = select(schedule.id).where(
                    schedule.agent_scenario_id == scenario.id, schedule.tenant_id != sc_tenant_id
                )
                if await session.scalar(select(foreign.exists())):
                    return missing

            sc_name = scenario.name
            pause_comment = f"Сценарий «{sc_name}» удалён — назначьте новый сценарий перед возобновлением"

            paused_canonical = 0
            open_tasks = list(
                (
                    await session.scalars(
                        select(Task)
                        .where(
                            Task.tenant_id == sc_tenant_id,
                            Task.status.in_(OPEN_STATUSES),
                            Task.deleted_at.is_(None),
                        )
                        .order_by(Task.id)
                        .with_for_update()
                    )
                ).all()
            )
            if open_tasks:
                task_ids = tuple(t.id for t in open_tasks)
                revisions = list(
                    (
                        await session.scalars(
                            select(TaskPlanRevision)
                            .where(
                                TaskPlanRevision.tenant_id == sc_tenant_id,
                                TaskPlanRevision.task_id.in_(task_ids),
                            )
                            .order_by(TaskPlanRevision.task_id, TaskPlanRevision.revision.desc())
                        )
                    ).all()
                )
                latest_rev: dict[int, TaskPlanRevision] = {}
                for rev in revisions:
                    if rev.task_id not in latest_rev:
                        latest_rev[rev.task_id] = rev

                for task in open_tasks:
                    stored = latest_rev.get(task.id)
                    if stored is None:
                        continue
                    try:
                        raw_definition = json.loads(decrypt_pii(stored.definition_encrypted))
                        plan, raw_methodology = _latest_definition(stored)
                    except (ExecutionPlanError, PIIError, ValueError, KeyError, TypeError):
                        continue

                    referenced, detached_plan = _detach_scenario_from_plan(plan, scenario.id)
                    if not referenced:
                        continue

                    task.paused_at = now
                    task.paused_by_user_id = actor_user_id
                    task.pause_comment_encrypted = pause_comment
                    if task.status == "in_progress":
                        task.status = "todo"
                    task.version += 1

                    trigger = await session.scalar(
                        select(TaskTrigger)
                        .where(TaskTrigger.tenant_id == sc_tenant_id, TaskTrigger.task_id == task.id)
                        .with_for_update()
                    )
                    if trigger is not None:
                        trigger.enabled = False
                        trigger.next_due_at = None

                    if detached_plan is not None:
                        new_revision = stored.revision + 1
                        remaining_ids = {
                            str(step.scenario_id) for step in detached_plan.steps if step.scenario_id is not None
                        }
                        old_scenarios = (
                            raw_methodology.get("scenarios") or {} if isinstance(raw_methodology, dict) else {}
                        )
                        kept_scenarios = {k: v for k, v in old_scenarios.items() if k in remaining_ids}
                        new_def: dict[str, Any] = {
                            "plan": detached_plan.model_dump(mode="json"),
                            "methodology": {"renderer_version": 1, "scenarios": kept_scenarios},
                        }
                        if isinstance(raw_definition, dict) and raw_definition.get("payer_user_id") is not None:
                            new_def["payer_user_id"] = raw_definition["payer_user_id"]
                        encrypted = encrypt_pii(_encode(new_def))
                        session.add(
                            TaskPlanRevision(
                                tenant_id=sc_tenant_id,
                                task_id=task.id,
                                revision=new_revision,
                                scheduled_principal_id=(
                                    stored.scheduled_principal_id if detached_plan.trigger.type == "schedule" else None
                                ),
                                definition_encrypted=encrypted,
                            )
                        )
                        await session.flush()
                        session.add_all(
                            TaskPlanBinding(
                                tenant_id=sc_tenant_id,
                                task_id=task.id,
                                revision=new_revision,
                                name=binding.name,
                                **_binding_values(binding),
                            )
                            for binding in detached_plan.bindings
                        )
                        if trigger is not None:
                            trigger.revision = new_revision
                    paused_canonical += 1

            legacy_tasks = []
            if schedule is not None:
                query = (
                    select(schedule)
                    .options(load_only(schedule.id, schedule.agent_scenario_id, schedule.is_active))
                    .where(schedule.tenant_id == sc_tenant_id, schedule.agent_scenario_id == scenario.id)
                    .with_for_update()
                )
                legacy_tasks = (await session.scalars(query)).all()
            paused_legacy = 0
            for legacy in legacy_tasks:
                legacy.agent_scenario_id = None
                if legacy.is_active:
                    legacy.is_active = False
                    paused_legacy += 1

            await session.delete(scenario)
            await session.commit()

        logger.info(
            "Safely deleted scenario %s (%s): paused %d canonical tasks, paused %d / detached %d legacy tasks",
            scenario_id,
            sc_name,
            paused_canonical,
            paused_legacy,
            len(legacy_tasks),
        )
        return {
            "deleted": True,
            "not_found": False,
            "id": scenario_id,
            "name": sc_name,
            "paused_tasks": paused_canonical,
            "paused_legacy_tasks": paused_legacy,
            "detached_legacy_tasks": len(legacy_tasks),
            "total_paused": paused_canonical + paused_legacy,
        }

    async def delete_scenario(self, scenario_id: int) -> bool:
        """Delete a bot scenario safely (pausing and detaching active linked tasks)."""
        res = await self.delete_scenario_safely(scenario_id)
        return bool(res.get("deleted"))

    async def get_active_scenarios(self) -> list[AgentScenario]:
        """Get all active scenarios."""
        return await AgentScenario.objects.filter(is_active=True)

    async def toggle_scenario_status(self, scenario_id: int, is_active: bool) -> Optional[AgentScenario]:
        """
        Toggle scenario active status.

        Args:
                scenario_id: Scenario ID
                is_active: New active status

        Returns:
                Updated AgentScenario object or None if not found
        """
        return await self.update_scenario(scenario_id, is_active=is_active)


# Convenience singleton-like helper
scenario_service = ScenarioService()
