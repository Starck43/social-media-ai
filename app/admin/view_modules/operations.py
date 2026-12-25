"""Operations SQLAdmin views."""

from __future__ import annotations

from sqladmin.pagination import Pagination
from starlette.responses import JSONResponse

from app.admin import job_controls
from app.models.managers.job_manager import valid_job_key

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
    SelectField,
    action,
    expose,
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


class AgentTaskAdmin(BaseAdmin):
    """Post-contraction compatibility surface for issued admin URLs and grants."""

    identity = "agent-task"
    permission_model = "agenttask"
    model = None

    def __init__(self):
        # SQLAdmin still uses the column metadata for empty lists and CSV headers.
        self._custom_actions_in_list = {}
        self._custom_actions_in_detail = {}
        self._custom_actions_confirmation = {}
        self._column_labels = self.column_labels
        self._list_prop_names = self._export_prop_names = self.column_list
        self._sort_fields = self.column_sortable_list
        self._search_fields = self.column_searchable_list
        self._list_formatters = self.column_formatters
        self._list_formatter_accepts_request = self._build_formatter_request_support(self._list_formatters)
        self._column_type_formatters = self.column_type_formatters

    def is_visible(self, request: Request) -> bool:
        # The current task operations panel retains its own navigation and access.
        return False

    async def list(self, request):
        self._workspace()
        # Keep validation and bounds for issued list/bookmark URLs.
        self.validate_page_number(request.query_params.get("page"), 1)
        size = self.validate_page_number(request.query_params.get("pageSize"), self.page_size)
        sort = request.query_params.get("sortBy")
        if size < 1 or (sort and sort not in self._sort_fields):
            raise HTTPException(status_code=400, detail="Invalid schedule list parameters")
        return Pagination(rows=[], count=0, page=1, page_size=min(size, max(self.page_size_options)))

    async def get_model_objects(self, request, limit=0):
        self._workspace()
        return []

    async def get_object_for_details(self, request):
        if self._schedule_key(request.path_params["pk"]):
            self._workspace()
        return None

    @staticmethod
    def _schedule_key(value):
        if not isinstance(value, str) or len(value) > 10 or not value.isascii() or not value.isdigit():
            return None
        key = int(value)
        return key if valid_job_key(key) else None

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

    # T148 retains a synthetic display fixture; production has no schedule rows.
    column_formatters = {"dry_run": lambda m, a: "Да" if m.dry_run else "Нет", **BaseAdmin.column_formatters}

    @staticmethod
    def _workspace() -> int | None:
        from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass

        if is_bypass():
            return None
        tenant_id = current_tenant_id()
        if not valid_job_key(tenant_id):
            raise TenantContextError("Schedule history requires a selected workspace")
        return tenant_id

    async def count(self, request, stmt=None) -> int:
        self._workspace()
        return 0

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
        task_id = self._schedule_key(pks.split(",")[0])
        if task_id is None:
            return RedirectResponse(request.url_for("admin:list", identity=self.identity), status_code=303)
        return await self._run_task_now(request, task_id)

    async def _run_task_now(self, request: Request, task_id: int):
        """Keep stale submissions fail-closed without inspecting a retired ID."""
        from app.core.tenant_context import current_tenant_id, tenant_scope

        admin_user = self.get_admin_user(request)
        if admin_user is None or not getattr(admin_user, "is_active", False):
            raise HTTPException(status_code=403, detail="Доступ запрещён: оператор не аутентифицирован")

        if valid_job_key(task_id):
            with tenant_scope(current_tenant_id(), bypass=bool(getattr(admin_user, "is_superuser", False))):
                self._workspace()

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
