"""Global service availability. Only the platform owner may change this ceiling."""

from fastapi import HTTPException
from sqladmin import BaseView, expose
from sqlalchemy import select
from starlette.responses import RedirectResponse

from app.core.database import async_session_maker
from app.integrations.catalog import PROVIDERS
from app.models import ConnectorProvider
from app.services.web_research.policy import is_superuser

from .csrf import verify_request_token


class ProviderAccessAdmin(BaseView):
    name = name_plural = "Доступ к сервисам"
    icon = "fa fa-lock"
    category = "Пользователи и доступ"
    category_icon = "fa fa-users"

    def is_accessible(self, request):
        actor = getattr(request.state, "admin_user", None)
        return bool(actor and actor.is_active and actor.is_superuser)

    is_visible = is_accessible

    @expose("/provider-access", methods=["GET", "POST"])
    async def provider_access(self, request):
        if not self.is_accessible(request):
            raise HTTPException(403)
        async with async_session_maker() as session, session.begin():
            if not await is_superuser(session, request.state.admin_user.id):
                raise HTTPException(403)
            if request.method == "POST":
                fields = await request.form()
                if not verify_request_token(request, fields.get("csrf_token")):
                    raise HTTPException(403)
                key, access = fields.get("provider_id"), fields.get("access")
                if key not in PROVIDERS or access not in ("superuser", "workspace"):
                    raise HTTPException(400)
                row = await session.get(ConnectorProvider, key, with_for_update=True)
                if row is None:
                    raise HTTPException(404)
                row.superuser_only = access == "superuser"
                return RedirectResponse("/admin/provider-access", 303)
            rows = await session.scalars(select(ConnectorProvider).order_by(ConnectorProvider.provider_id))
            services = [(row, PROVIDERS[row.provider_id].label) for row in rows if row.provider_id in PROVIDERS]
        response = await self.templates.TemplateResponse(
            request, "sqladmin/provider_access.html", dict(title=self.name, model_view=self, services=services)
        )
        response.headers["Cache-Control"] = "no-store"
        return response
