from pathlib import Path

from jinja2 import pass_context
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.staticfiles import StaticFiles

from app.admin.authorization import AdminAuthorizationBackend
from app.admin.csrf import CSRFTokenManager, issue_token
from app.admin.session import AdminAsyncSession
from app.core.config import settings
from app.core.database import async_engine
from app.templates.filters import register_template_filters

from .auth import AdminAuthBackend
from .connector_registry import ConnectorRegistryAdmin
from .connector_setup import ConnectorSetupAdmin
from .file_catalog import FileCatalogAdmin
from .inlines import related_inlines
from .knowledge_registry import KnowledgeRegistryAdmin
from .provider_access import ProviderAccessAdmin
from .registry import TableRegistryAdmin
from .related import RelatedAdmin, related_controls, related_token
from .search_policy import SearchPolicyAdmin
from .view_modules.plan_model_grants import PlanModelGrantAdmin
from .views import (
    AgentScenarioAdmin,
    AgentTaskAdmin,
    AIAnalyticsAdmin,
    BotActionAdmin,
    CollectedItemAdmin,
    JobAdmin,
    LLMModelAdmin,
    LLMProviderAdmin,
    NotificationAdmin,
    PermissionAdmin,
    PlatformAdmin,
    RoleAdmin,
    ScenarioTemplateAdmin,
    SourceAdmin,
    TenantAdmin,
    UserAdmin,
    UserCredentialAdmin,
)
from .work_task_ops import WorkTaskOpsAdmin

# Get the project root directory
PROJECT_ROOT = Path(__file__).parent.parent.parent


def _render_analysis(summary_data):
    """Shared `summary_data` → display structure, used by the admin detail page.

    The same helper the web UI (`/analytics/{id}`) renders through, so the
    two surfaces extract and display the stored analysis identically.
    """
    from app.services.ai.analysis_render import render_analysis

    return render_analysis(summary_data)


def setup_admin(app):
    """Initialize SQLAdmin with all views."""

    # --- CSRF ---
    # Reuse the manager `app/main.py` already published: one token issuer per
    # process, so every surface verifies the tokens any of them minted.
    csrf_manager = getattr(app.state, "csrf_manager", None) or CSRFTokenManager(
        secret_key=settings.SECRET_KEY, expire_minutes=60 * 24
    )
    app.state.csrf_manager = csrf_manager

    from .endpoints import router as admin_router

    app.include_router(admin_router)

    # --- AdminAuthBackend ---
    authentication_backend = AdminAuthBackend(secret_key=settings.SECRET_KEY, csrf_manager=app.state.csrf_manager)

    # --- SQLAdmin instance ---
    admin = RelatedAdmin(
        app=app,
        engine=async_engine,
        session_maker=async_sessionmaker(async_engine, class_=AdminAsyncSession, expire_on_commit=False),
        authentication_backend=authentication_backend,
        authorization_backend=AdminAuthorizationBackend(),
        base_url="/admin",
        title="AI Assistant",
        logo_url="/static/logo.png",
        templates_dir=str(PROJECT_ROOT / "app" / "templates"),
    )

    # sqladmin mounts itself as a sub-application at `/admin`, so inside console
    # routes `request.app` is that Starlette app, not the FastAPI one. Publish
    # the same manager on both states: templates and `verify_request_token`
    # resolve it from `request.app.state` and must find it on either surface.
    admin.admin.state.csrf_manager = csrf_manager
    admin.admin.state.admin = admin

    @pass_context
    def _csrf_token(context):
        # Templates render per request, so the token binds to that session;
        # without a request (e.g. shell rendering) fall back to an unbound token.
        request = context.get("request")
        if request is None:
            return csrf_manager.generate_token()
        return issue_token(request)

    admin.templates.env.globals.update(
        {
            "csrf_token": _csrf_token,
            "settings": settings,
            "debug": settings.DEBUG,
            "render_analysis": _render_analysis,
            "related_controls": related_controls,
            "related_inlines": related_inlines,
            "related_token": related_token,
        }
    )

    if admin.templates.env is not None:
        register_template_filters(admin.templates.env)

    app.mount("/static", StaticFiles(directory=str(Path(__file__).resolve().parents[1] / "static")), name="static")
    app.state.admin = admin
    if not hasattr(app, "extra"):
        app.extra = {}
    app.extra["admin"] = admin

    # --- Views configs ---
    view_configs = [
        UserAdmin,
        RoleAdmin,
        PermissionAdmin,
        PlatformAdmin,
        SourceAdmin,
        CollectedItemAdmin,
        AgentScenarioAdmin,
        ScenarioTemplateAdmin,
        AgentTaskAdmin,
        BotActionAdmin,
        AIAnalyticsAdmin,
        JobAdmin,
        NotificationAdmin,
        LLMProviderAdmin,
        LLMModelAdmin,
        PlanModelGrantAdmin,
        TenantAdmin,
        UserCredentialAdmin,
    ]

    # The owner's read-only map of every table, first in the menu so the widest
    # surface is not buried under the model pages it summarises.
    admin.add_view(TableRegistryAdmin)
    admin.add_view(ConnectorRegistryAdmin)
    admin.add_view(FileCatalogAdmin)
    admin.add_view(KnowledgeRegistryAdmin)
    for view_class in view_configs:
        admin.add_view(view_class)
    # Catalog and task surfaces register last so the menu category order stays stable.
    admin.add_view(ConnectorSetupAdmin)
    admin.add_view(ProviderAccessAdmin)
    admin.add_view(SearchPolicyAdmin)
    admin.add_view(WorkTaskOpsAdmin)

    return admin
