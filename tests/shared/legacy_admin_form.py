"""Unregistered historical schedule form for comparison tests only."""

from __future__ import annotations

from app.admin.view_modules._shared import (
    AgentScenario,
    AgentTask,
    Any,
    BaseAdmin,
    FilteredSelectMultipleField,
    JobType,
    SelectField,
    datetime,
    timedelta,
    timezone,
)


class HistoricalTaskForm(BaseAdmin, model=AgentTask):
    can_create = can_edit = can_delete = False

    form_columns = [
        "tenant",
        "name",
        "job_type",
        "cron_expr",
        "sources",
        "agent_scenario",
        "payload",
        "is_active",
        # Trigger/action configuration lives here, not on the scenario: it
        # describes what this run does with its own analyses.
        "trigger_type",
        "trigger_config",
        "action_type",
        "rate_limit_per_hour",
        "cooldown_seconds",
        "dry_run",
    ]

    form_overrides = {
        "sources": FilteredSelectMultipleField,
        "is_active": SelectField,
        "job_type": SelectField,
        **BaseAdmin.form_overrides,
    }

    form_widget_args = {
        "name": {"placeholder": "Например: my-collection"},
        "cron_expr": {"placeholder": "0 * * * *"},
        "payload": {"rows": 8, "placeholder": '{"period": "day", "collection": {"content_types": ["posts"]}}'},
        "trigger_config": {
            "rows": 5,
            "placeholder": '{\n  "keywords": ["жалоба", "проблема"],\n  "mode": "any"\n}',
        },
    }

    form_args = {
        "tenant": {
            "label": "Рабочее пространство",
            "description": "Владелец задачи: выберите Ваше рабочее пространство из списка",
        },
        "name": {
            "label": "Название",
            "description": "Уникальное системное имя задачи, например daily-digest или my-collection",
        },
        "job_type": {
            "label": "Тип задачи",
            "description": "Вид операции: сбор данных, отправка дайджеста, анализ или рефлексия",
            "choices": JobType.choices(),
            "coerce": str,
        },
        "cron_expr": {
            "label": "Cron-выражение",
            "description": "Расписание из 5 полей: минута час день месяц день-недели (например, '0 * * * *')",
        },
        "sources": {
            "label": "Источники",
            "description": "Источники, над которыми работает задача. Пусто — все активные источники",
        },
        "agent_scenario": {
            "label": "Сценарий бота",
            "description": "Сценарий анализа и реакции; пусто — используется сценарий по умолчанию",
        },
        "payload": {
            "label": "Параметры",
            "description": (
                'JSON задачи, например {"period": "day"}. VK: task_plan.vk_access = '
                '{"mode":"api"} либо {"mode":"user","credential_id":ID}. '
                "Режим, аккаунт, scopes, срок и матрица методов: "
                "/admin/agent-task/vk-connections?tenant_id=ID (только свои подключения). "
                "Сбор (job_type=analyze): collection — "
                "content_types (posts|comments), engagement_types (likes|reposts), limit, queries, "
                "city {name, mode}, discovery {people, communities, queries}, comments "
                "{max_per_post, total}, candidates {limit, confirm}, date_window {start, end}. "
                "Выборка (docs/connectors/COLLECTION.md#task-selection-contract): tracked_users — авторы из источников задачи, "
                "чьи записи анализируются (пусто — записи самих источников); keywords_list + "
                "keywords_match (any|all) — фразы, которые должны быть в записи. Что и где собирать, "
                "задаёт задача; сценарий отвечает за методику анализа"
            ),
        },
        "dry_run": {
            "label": "Тестовый прогон (dry-run)",
            "description": "Задача отрабатывает без записи собранных данных и без вызова модели",
        },
        "is_active": {
            "label": "Активна",
            "choices": [(True, "Да"), (False, "Нет")],
            "coerce": lambda x: x == "True" if isinstance(x, str) else bool(x),
            "description": "Выключенная задача не запускается планировщиком",
        },
        **BaseAdmin.form_args,
    }

    async def on_model_change(self, data: dict, model: Any, is_created: bool, request=None) -> None:
        """Schedule a task saved through the admin form.

        The admin form omits `next_run_at`, so a task created/edited here would
        otherwise never become due. Compute it from the cron expression so
        admin-created tasks actually fire (a @once task is scheduled ~1 min out).
        """
        from app.services.collection.intent import CollectionIntentError, collection_error_message
        from app.services.task_creation import project_task_plan_create, resolve_task_plan_create
        from app.services.task_plans import apply_task_plan, parse_task_plan, validate_vk_access_retained

        job_type = data.get("job_type") or getattr(model, "job_type", "") or ""
        try:
            payload = self._prepare_collection_payload(data, model, job_type)
            if "task_plan" in payload:
                plan_raw = payload["task_plan"]
                if is_created:
                    creation = resolve_task_plan_create(plan_raw)
                    self._validate_task_plan_fields(data, model, creation.plan)
                    payload = project_task_plan_create(payload, creation, job_type=job_type).payload
                else:
                    plan = parse_task_plan(plan_raw)
                    self._validate_task_plan_fields(data, model, plan)
                    payload = apply_task_plan(payload, plan_raw, job_type=job_type)
            validate_vk_access_retained(getattr(model, "payload", None), payload, job_type=job_type)
            data["payload"] = payload
        except CollectionIntentError as exc:
            raise ValueError(collection_error_message(str(exc))) from None
        except ValueError as exc:
            raise ValueError(str(exc)) from None
        active = self._hold_new_task_plan_for_owner_activation(data, model, is_created, request)
        tenant_id = self._task_tenant_id(data, model)
        await self._validate_active_task_sources(data, active, job_type, tenant_id)
        await self._warn_about_missing_scenario_targets(data, model, request)
        await self._schedule_next_task_run(data, model, tenant_id)
        await super().on_model_change(data, model, is_created, request)

    @staticmethod
    def _prepare_collection_payload(data: dict, model: Any, job_type: str) -> dict:
        """Validate the form's JSON object and canonicalize collection fields."""
        from collections.abc import Mapping

        from app.services.collection.intent import apply_collection

        raw_payload = data["payload"] if "payload" in data else getattr(model, "payload", None)
        if raw_payload is None:
            raw_payload = {}
        if not isinstance(raw_payload, Mapping):
            raise ValueError('Параметры задачи: нужен JSON-объект, например {"period": "day"}')
        return apply_collection(dict(raw_payload), raw_payload.get("collection"), job_type=job_type)

    @staticmethod
    def _validate_task_plan_fields(data: dict, model: Any, plan: Any) -> None:
        """Keep form schedule, selected sources and scenario consistent with the plan."""
        from app.services.task_plans import TaskPlanError

        planned_cron = "@once" if plan.trigger.type == "once" else plan.trigger.cron
        cron_value = data.get("cron_expr") or getattr(model, "cron_expr", None)
        if cron_value != planned_cron:
            raise TaskPlanError("cron_expr must match task_plan.trigger")
        raw_sources = data.get("sources")
        if plan.source_scope == "selected" and raw_sources is not None:
            linked_ids = sorted(getattr(source, "id", source) for source in raw_sources)
            if linked_ids != sorted(plan.source_ids):
                raise TaskPlanError("Admin source selection must match task_plan.source_scope")
        raw_scenario = data.get("agent_scenario")
        selected_scenario = getattr(raw_scenario, "id", raw_scenario)
        if selected_scenario is not None and selected_scenario != plan.scenario_id:
            raise TaskPlanError("Admin scenario must match task_plan.scenario_id")
        if plan.source_scope != "selected":
            data["sources"] = []

    @staticmethod
    def _hold_new_task_plan_for_owner_activation(data: dict, model: Any, is_created: bool, request: Any) -> bool:
        """Keep a newly-authored paid plan inactive until its workspace owner activates it."""
        from collections.abc import Mapping

        active = data.get("is_active", getattr(model, "is_active", False))
        if is_created and isinstance(data.get("payload"), Mapping) and "task_plan" in data["payload"]:
            active = False
            data["is_active"] = False
            if request is not None and getattr(request, "session", None) is not None:
                request.session["admin_message"] = {
                    "type": "warning",
                    "message": "Новая задача сохранена неактивной: владелец пространства должен настроить оплату и активировать её.",
                }
        return active

    @staticmethod
    def _task_tenant_id(data: dict, model: Any) -> int | None:
        """Normalize the form's tenant value before comparing it to source IDs."""
        tenant_val = data.get("tenant") or getattr(model, "tenant_id", None)
        tenant_id = tenant_val.id if hasattr(tenant_val, "id") else tenant_val
        if tenant_id is not None:
            try:
                tenant_id = int(tenant_id)
            except (TypeError, ValueError):
                tenant_id = None
        return tenant_id

    @staticmethod
    async def _validate_active_task_sources(data: dict, active: bool, job_type: str, tenant_id: int | None) -> None:
        # Guard: an active source-based task (collect/analyze) needs at least one
        # active source to operate on. Empty links fall back to "all active
        # sources", so the check is on the workspace, mirroring the web rule.
        from app.core.tenant_context import tenant_scope
        from app.models import Source
        from app.models.managers.agent_task_manager import AgentTaskManager

        if active and AgentTaskManager.requires_sources(job_type):
            submitted = data.get("sources") or []
            submitted_ids = [int(v) if isinstance(v, (int, str)) else getattr(v, "id", None) for v in submitted]
            submitted_ids = [i for i in submitted_ids if i is not None]
            with tenant_scope(bypass=True):
                if submitted_ids:
                    has_active = (
                        await Source.objects.filter(Source.id.in_(submitted_ids), tenant_id=tenant_id, is_active=True)
                        .values(Source.id)
                        .rows()
                    )
                else:
                    has_active = (
                        await Source.objects.filter(tenant_id=tenant_id, is_active=True).values(Source.id).rows()
                    )
            if not has_active:
                raise ValueError(
                    "Задача типа «сбор данных»/«анализ» не может быть активной без активного источника: "
                    "выберите хотя бы один источник или снимите флаг «Активна»"
                )

    @staticmethod
    async def _warn_about_missing_scenario_targets(data: dict, model: Any, request: Any) -> None:
        # Guard: missing target params for the scenario's analysis types.
        # Non-blocking warning: a task is still valid without them, but analysis
        # will have nothing specific to look for.
        from app.core.tenant_context import tenant_scope

        scenario_id_val = data.get("agent_scenario") or getattr(model, "agent_scenario_id", None)
        if scenario_id_val is not None:
            scenario_pk = (
                int(scenario_id_val)
                if isinstance(scenario_id_val, (int, str))
                else getattr(scenario_id_val, "id", None)
            )
            if scenario_pk and request is not None:
                with tenant_scope(bypass=True):
                    scenario = await AgentScenario.objects.filter(id=scenario_pk).first()
                if scenario and scenario.analysis_types:
                    from app.services.ai.param_registry import missing_target_params

                    task_payload = data.get("payload") or {}
                    missing = missing_target_params(scenario.analysis_types, task_payload)
                    if missing:
                        msg = (
                            "⚠️ Для сценария «"
                            + (scenario.name or str(scenario_pk))
                            + "» укажите в параметрах задачи: "
                            + ", ".join(missing)
                        )
                        # Starlette's Session is dict-like and has no `flash()`
                        # (that is Flask) — the save used to die here with
                        # AttributeError. The admin layout renders this key as a toast.
                        session = getattr(request, "session", None)
                        if session is not None:
                            session["admin_message"] = {"type": "warning", "message": msg}

    @staticmethod
    async def _schedule_next_task_run(data: dict, model: Any, tenant_id: int | None) -> None:
        cron_expr = (data.get("cron_expr") or getattr(model, "cron_expr", "") or "").strip()
        if cron_expr and getattr(model, "next_run_at", None) is None:
            if cron_expr == "@once":
                data["next_run_at"] = datetime.now(timezone.utc) + timedelta(minutes=1)
            else:
                from app.core.tenant_context import tenant_scope
                from app.models import Tenant
                from app.tasks.cron import next_run_at as compute_next
                from app.tasks.cron import resolve_tz

                # The workspace's own zone, same rule as the web form and the
                # runner; a task scheduled here in the global zone would move by
                # the offset between the two on its first fire.
                with tenant_scope(bypass=True):
                    tenant = await Tenant.objects.get(id=tenant_id) if tenant_id else None
                from app.services.task_plans import task_plan_timezone

                task_plan = (data.get("payload") or {}).get("task_plan")
                data["next_run_at"] = compute_next(
                    cron_expr,
                    task_plan_timezone(task_plan, resolve_tz(tenant)),
                )
