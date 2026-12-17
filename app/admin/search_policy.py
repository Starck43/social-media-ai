"""Superuser-only, workspace-scoped web discovery controls."""

from fastapi import HTTPException
from sqladmin import BaseView, expose
from sqlalchemy import select
from starlette.responses import RedirectResponse

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import Tenant, WorkspaceConnection
from app.services.web_research.policy import PROVIDER, SearchPolicy, is_superuser, policy_for, policy_row
from app.services.web_research.service import deployment_settings

from .csrf import verify_request_token


class SearchPolicyAdmin(BaseView):
    name = name_plural = "Поиск в интернете"
    icon = "fa fa-search"
    category = "Пользователи и доступ"
    category_icon = "fa fa-users"

    def is_accessible(self, request):
        actor = getattr(request.state, "admin_user", None)
        return bool(actor and actor.is_superuser)

    is_visible = is_accessible

    @expose("/search-policy", methods=["GET", "POST"])
    async def search_policy(self, request):
        if not self.is_accessible(request):
            raise HTTPException(403)
        actor = request.state.admin_user
        write = request.method == "POST"
        fields = await request.form() if write else request.query_params
        if write and not verify_request_token(request, fields.get("csrf_token")):
            raise HTTPException(403)
        try:
            selected = int(fields.get("tenant_id", 0))
        except (TypeError, ValueError):
            raise HTTPException(400) from None
        installed = bool(
            deployment_settings.api_key.get_secret_value().strip() and deployment_settings.folder_id.strip()
        )
        async with async_session_maker() as session, session.begin():
            if not await is_superuser(session, actor.id):
                raise HTTPException(403)
            tenants = (
                await session.execute(
                    select(Tenant.id, Tenant.name).where(Tenant.is_active.is_(True)).order_by(Tenant.name)
                )
            ).all()
            if not selected and not write and tenants:
                selected = tenants[0].id
            if selected not in {row.id for row in tenants}:
                raise HTTPException(404)
            with tenant_scope(selected):
                if write:
                    try:
                        policy = SearchPolicy(access=fields["access"], daily_limit=int(fields["daily_limit"]))
                    except (KeyError, ValueError, TypeError):
                        raise HTTPException(400, "Проверьте уровень доступа и лимит") from None
                    if policy.access != "disabled" and (not installed or not policy.daily_limit):
                        raise HTTPException(400, "Нужны ключ, каталог и положительный лимит")
                    await session.scalar(select(Tenant.id).where(Tenant.id == selected).with_for_update())
                    row = await policy_row(session, selected, lock=True)
                    if row is None:
                        row = WorkspaceConnection(
                            tenant_id=selected,
                            platform="web",
                            provider_id=PROVIDER,
                            schema_version=1,
                            label="Yandex Search API",
                            auth_method="deployment",
                            account_key="yandex-search-v2",
                        )
                        session.add(row)
                    row.owner_user_id = actor.id
                    row.is_active = True
                    row.state = "verified"
                    row.config = policy.model_dump()
                    await session.flush()
                    return RedirectResponse(f"/admin/search-policy?tenant_id={selected}", 303)
                policy = await policy_for(session, selected, deployment_settings)
        response = await self.templates.TemplateResponse(
            request,
            "sqladmin/search_policy.html",
            dict(
                title=self.name, model_view=self, tenants=tenants, selected=selected, policy=policy, installed=installed
            ),
        )
        response.headers["Cache-Control"] = "no-store"
        return response
