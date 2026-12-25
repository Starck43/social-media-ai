"""Operations SQLAdmin views."""

from __future__ import annotations

from starlette.responses import JSONResponse

from app.admin import job_controls
from app.models import AgentTask
from app.tasks.schedule_storage import legacy_schedules_available

from ._shared import (
    ActionType,
    Any,
    BaseAdmin,
    BotAction,
    BotActionStatus,
    HTTPException,
    Job,
    RedirectResponse,
    Request,
    Select,
    SelectField,
    action,
    cron_to_human,
    expose,
    logger,
    logging,
    validators,
)

logger = logging.getLogger(__name__)


class BotActionAdmin(BaseAdmin, model=BotAction):
    identity = "bot-action"
    can_edit = False
    can_delete = False
    """
    Read-only capability-neutral proposal/audit ledger. action_send only previews.
    Approval/cancel transitions must go through the actor-bound manager.
    """

    name = "Действие бота"
    name_plural = "Действия ботов"
    list_hint = (
        "Сверьте действие с источником и сценарием. Перед повтором проверьте статус и признак тестового запуска."
    )
    icon = "fa fa-bolt"
    category = "Задачи и операции"
    category_icon = "fa fa-cogs"
    can_create = False
    form_columns = []

    inline_columns = ["id", "action_type", "status", "dry_run", "created_at"]
    column_list = ["id", "agent_scenario_id", "source_id", "action_type", "status", "dry_run", "created_at"]
    column_searchable_list = ["status", "action_type"]
    column_sortable_list = ["created_at", "status"]
    column_default_sort = [("created_at", True)]

    column_labels = dict(
        {
            "id": "ID",
            "agent_scenario_id": "Сценарий",
            "source_id": "Источник",
            "analytics_id": "Аналитика",
            "action_type": "Тип действия",
            "status": "Статус",
            "payload": "Данные действия",
            "result": "Результат",
            "error": "Ошибка",
            "dry_run": "Тестовый запуск",
            "confirmed_by": "Подтверждено пользователем",
            "confirmed_at": "Время подтверждения",
            "attempts": "Попытки",
        },
        **BaseAdmin.column_labels,
    )

    form_widget_args = {
        "status": {"readonly": False},
    }

    form_overrides = {
        # SelectField override keeps the choices from form_args below (the default
        # enum converter would replace them with raw enum names)
        "status": SelectField,
        **BaseAdmin.form_overrides,
    }

    form_args = {
        "status": {
            "label": "Статус",
            "description": "Можно поправить вручную, например отменить зависшую запись PENDING",
            "choices": BotActionStatus.choices(),
            "coerce": str,
            "validators": [validators.AnyOf([value for value, _ in BotActionStatus.choices()])],
        },
        **BaseAdmin.form_args,
    }

    column_formatters = {
        "dry_run": lambda m, a: "✅ Да" if m.dry_run else "❌ Нет",
        "action_type": lambda m, a: m.action_type.label if m.action_type is not None else "—",
        "status": lambda m, a: m.status.label if m.status is not None else "—",
        **BaseAdmin.column_formatters,
    }

    column_formatters_detail = {
        "action_type": lambda m, a: m.action_type.label if m.action_type is not None else "—",
        "status": lambda m, a: m.status.label if m.status is not None else "—",
    }


class AgentTaskAdmin(BaseAdmin, model=AgentTask):
    @expose("/vk-connections", methods=["GET"])
    async def vk_connections(self, request: Request):
        """Metadata for the signed-in operator's own workspace connection only."""
        from app.core.permissions import permission_scope
        from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
        from app.services.social.vk_connections import connection_catalog

        actor = self.get_admin_user(request)
        try:
            tenant_id = int(request.query_params.get("tenant_id", ""))
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="workspace_required") from None
        if not is_bypass() and current_tenant_id() != tenant_id:
            raise HTTPException(status_code=403, detail="workspace_selection_mismatch")
        if actor is None or type(getattr(actor, "id", None)) is not int:
            raise HTTPException(status_code=403, detail="workspace_actor_required")
        try:
            with tenant_scope(tenant_id), permission_scope(actor):
                catalog = await connection_catalog(tenant_id=tenant_id, actor_id=actor.id)
        except PermissionError:
            raise HTTPException(status_code=403, detail="vk_access_unavailable") from None
        return JSONResponse(catalog)

    @expose("/vk-search-categories", methods=["GET"])
    async def vk_search_categories(self, request: Request):
        """Declared VK search-result categories; read-only, operator-authenticated.

        Deployment-level registry metadata, not member data: any authenticated
        operator may read it. A `mocked` status is not a live availability
        claim; Q-5 owns the method/profile evidence gate.
        """
        from app.services.collection.search_categories import category_catalog

        actor = self.get_admin_user(request)
        if actor is None or type(getattr(actor, "id", None)) is not int:
            raise HTTPException(status_code=403, detail="workspace_actor_required")
        return JSONResponse({"categories": category_catalog(), "gate": "docs/audit/q/q-5.md"})

    name = "Задача"
    name_plural = "Задачи"
    list_hint = "Проверьте расписание, режим запуска и последнее состояние автоматизации."
    icon = "fa fa-clock"
    category = "Задачи и операции"
    category_icon = "fa fa-cogs"

    # Historical schedules are read-only. Old run-now links only redirect
    # or explain the refusal to an authenticated operator.
    can_create = False
    can_edit = False
    can_delete = False

    def get_form_columns(self) -> list[str]:
        # SQLAdmin treats an empty form_columns setting as all model fields.
        return []

    async def scaffold_form(self, rules: list[str] | None = None):
        raise HTTPException(status_code=403, detail="admin_legacy_task_write_disabled")

    async def on_model_change(self, data: dict, model: Any, is_created: bool, request=None) -> None:
        raise HTTPException(status_code=403, detail="admin_legacy_task_write_disabled")

    async def insert_model(self, request: Request, data: dict) -> Any:
        raise HTTPException(status_code=403, detail="admin_legacy_task_write_disabled")

    async def update_model(self, request: Request, pk: str, data: dict) -> Any:
        raise HTTPException(status_code=403, detail="admin_legacy_task_write_disabled")

    async def delete_model(self, request: Request, pk: Any) -> None:
        raise HTTPException(status_code=403, detail="admin_legacy_task_write_disabled")

    # Retain the original permission requirement even for a stale form.
    action_permissions = {"run-now": ActionType.UPDATE}

    inline_columns = ["id", "name", "job_type", "is_active", "next_run_at", "last_status"]
    column_list = [
        "id",
        "tenant",
        "name",
        "job_type",
        "cron_expr",
        "is_active",
        "dry_run",
        "next_run_at",
        "last_run_at",
        "last_status",
    ]
    column_searchable_list = ["name", "job_type"]
    column_sortable_list = ["name", "job_type", "is_active", "next_run_at"]
    column_labels = dict(
        {
            "id": "ID",
            "tenant": "Рабочее пространство",
            "name": "Название",
            "job_type": "Тип",
            "cron_expr": "Расписание",
            "payload": "Параметры",
            "is_active": "Активна",
            "next_run_at": "Следующий запуск",
            "last_run_at": "Последний запуск",
            "last_status": "Статус",
            "last_error": "Ошибка",
            "sources": "Источники",
            "agent_scenario": "Сценарий агента",
            "trigger_type": "Тип триггера",
            "trigger_config": "Настройки триггера",
            "action_type": "Действие после анализа",
            "rate_limit_per_hour": "Лимит действий в час",
            "cooldown_seconds": "Пауза между действиями (сек)",
            "dry_run": "Тестовый прогон (dry-run)",
        },
        **BaseAdmin.column_labels,
    )

    column_formatters = {
        # next_run_at / last_run_at inherit the shared DD.MM.YYYY HH:MM formatter
        "last_status": lambda m, a: m.last_status or "—",
        "cron_expr": lambda m, a: cron_to_human(m.cron_expr),
        "dry_run": lambda m, a: "Да" if m.dry_run else "Нет",
        "sources": lambda m, a: ", ".join(s.name for s in m.sources) or "Все активные",
        "agent_scenario": lambda m, a: m.agent_scenario.name if m.agent_scenario is not None else "—",
        **BaseAdmin.column_formatters,
    }

    history_available = staticmethod(legacy_schedules_available)

    async def _run_query(self, stmt):
        # Keep the guard and all loaders on SQLAdmin's scoped session.
        async with self.session_maker(expire_on_commit=False) as session:
            if not await self.history_available(session):
                return []
            return (await session.scalars(stmt)).unique().all()

    def _scoped_history(self, stmt: Select) -> Select:
        from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass

        if is_bypass():
            return stmt
        tenant_id = current_tenant_id()
        if type(tenant_id) is not int or tenant_id <= 0:
            raise TenantContextError("Schedule history requires a selected workspace")
        return stmt.where(self.model.tenant_id == tenant_id)

    async def count(self, request: Request, stmt: Select | None = None) -> int:
        from sqlalchemy import func, select

        if stmt is None:
            # A standalone count needs the same workspace filter as the list.
            stmt = select(func.count()).select_from(self.list_query(request).subquery())
        rows = await self._run_query(stmt)
        return rows[0] if rows else 0

    def list_query(self, request: Request) -> Select:
        from sqlalchemy.orm import load_only

        # SQLAdmin loads the tenant relation for list and export. Reserve
        # source and scenario lookups for the authorized detail page.
        names = dict.fromkeys([*self._list_prop_names, *self._export_prop_names, "tenant_id"])
        fields = [getattr(self.model, name) for name in names if name in self._mapper.column_attrs]
        return self._scoped_history(super().list_query(request)).options(load_only(*fields, raiseload=True))

    def details_query(self, request: Request) -> Select:
        return self._scoped_history(super().details_query(request))

    @action(name="run-now", add_in_list=False, add_in_detail=False, include_in_schema=False)
    async def run_now_action(self, request: Request):
        """Old bookmarks never offer a confirmation for an obsolete command."""
        return RedirectResponse(request.url_for("admin:list", identity=self.identity), status_code=303)

    @expose("/action/run-now", methods=["POST"])
    async def run_now_submit(self, request: Request):
        """Verify stale forms, but never consume them as a new launch intent."""
        from app.admin.actions import verified_action_form

        form = await verified_action_form(request)
        pks = str(form.get("pks", ""))
        if not pks:
            return RedirectResponse(request.url_for("admin:list", identity=self.identity), status_code=303)
        return await self._run_task_now(request, int(pks.split(",")[0]))

    async def _run_task_now(self, request: Request, task_id: int):
        """Limit any guidance to a schedule the authenticated actor can see."""
        from sqlalchemy import select

        from app.core.database import async_session_maker
        from app.core.tenant_context import current_tenant_id, tenant_scope

        admin_user = self.get_admin_user(request)
        if admin_user is None or not getattr(admin_user, "is_active", False):
            raise HTTPException(status_code=403, detail="Доступ запрещён: оператор не аутентифицирован")

        # The old POST needs only proof that the ID is in scope. Never
        # issue a launch or read the schedule payload from a stale form.
        with tenant_scope(current_tenant_id(), bypass=bool(getattr(admin_user, "is_superuser", False))):
            async with async_session_maker() as session:
                visible = None
                if await self.history_available(session):
                    stmt = self._scoped_history(select(self.model.id).where(self.model.id == task_id))
                    visible = await session.scalar(stmt)
        if visible is not None:
            request.session["admin_message"] = {
                "type": "error",
                "message": "Запуск по старому расписанию отключён. Откройте «Операции с задачами» и проверьте версию плана.",
            }
        return RedirectResponse(request.url_for("admin:list", identity=self.identity), status_code=303)


class JobAdmin(BaseAdmin, model=Job):
    """Global operator inspection; mutations use the scoped queue workflow."""

    name = "Выполнение"
    name_plural = "Очередь выполнения"
    list_hint = "Здесь видны отдельные задания и попытки выполнения. Одна задача может породить несколько заданий."
    icon = "fa fa-list"
    category = "Задачи и операции"
    category_icon = "fa fa-cogs"
    can_create = False
    # The edit page is an operation panel, never a generic field editor.
    can_edit = True
    can_import = False
    form_columns = ["job_type"]
    details_template = "sqladmin/job_details.html"
    edit_template = "sqladmin/job_edit.html"
    list_template = "sqladmin/job_list.html"
    column_formatters = {"status": job_controls.status_badge}
    column_default_sort = ("id", True)
    summary = staticmethod(job_controls.summary)
    controls = staticmethod(job_controls.controls)

    def list_query(self, request):
        return job_controls.queue_query(super().list_query(request), request)

    def count_query(self, request):
        return job_controls.queue_query(super().count_query(request), request)

    async def get_object_for_edit(self, request):
        if request.method != "GET":
            raise HTTPException(405)
        return await super().get_object_for_edit(request)

    async def update_model(self, request, pk, data):
        raise HTTPException(405)

    @expose("/operate/{operation:str}", methods=["GET", "POST"])
    async def operate_job(self, request: Request):
        return await job_controls.operate(self, request)

    can_delete = False
    can_export = False
    column_labels = {
        **BaseAdmin.column_labels,
        "job_type": "Тип задания",
        "status": "Статус",
        "run_at": "Запуск",
        "attempts": "Попытки",
        "task_run_id": "Запуск задачи",
        "max_attempts": "Лимит попыток",
    }
    inline_columns = ["id", "job_type", "status", "run_at", "attempts"]
    column_list = ["id", "tenant_id", "agent_task_id", "job_type", "status", "run_at", "attempts"]
    column_details_list = column_list + [
        "task_run_id",
        "max_attempts",
        "locked_at",
        "started_at",
        "finished_at",
        "created_at",
        "updated_at",
    ]
    column_sortable_list = ["id", "run_at", "status"]
    column_searchable_list = ["job_type", "status"]


__all__ = [name for name in globals() if not name.startswith("__")]
