"""Personal provider drawer through real ASGI sessions, no provider traffic."""

from sqlalchemy import delete

from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.models import LLMCatalog, LLMModel, LLMProvider
from app.models.managers.tenant_manager import tenants
from tests.shared.account_cleanup import purge_account
from tests.web.test_web_settings import _client, _csrf, _register

PAGE = "/web/settings?tab=models"


async def test_personal_model_activation_and_independent_chat_parameters():
    async with await _client() as client, await _client() as second:
        owner, tenant_id = await _register(client, "Drawer")
        other = None
        try:
            other, _ = await _register(second, "OtherDrawer")
            token = await _csrf(client, PAGE)
            payload = {
                "_csrf": token,
                "provider_name": "Fixture",
                "provider_uid": "fixture",
                "base_url": "https://fixture.invalid/v1",
                "model_db_id": ["", ""],
                "model_api_id": ["alpha", "beta"],
                "model_name": ["Alpha", "Beta"],
            }
            page = await client.post("/web/settings/models/save", data=payload)
            assert page.status_code == 200 and "Alpha" in page.text and "Beta" in page.text

            async def models():
                with permission_scope(owner):
                    return await LLMModel.objects.filter(owner_user_id=owner.id).order_by(LLMModel.id)

            first, second_model = await models()
            target = {"model_id": str(first.id), "provider_id": str(first.provider_id)}
            response = await client.post("/web/settings/models/probe", data={"_csrf": token, **target, "mode": "local"})
            assert f'data-result="{first.id}"' in response.text and 'class="llm-result llm-warning"' in response.text
            assert 'data-result="' not in (await client.get(PAGE)).text
            edit = {
                **payload,
                "provider_id": str(first.provider_id),
                "model_db_id": [str(first.id)],
                "model_name": ["Alpha"],
                "model_api_id": ["alpha-v2"],
            }
            await client.post("/web/settings/models/save", data=edit)
            assert [m.model_id for m in await models()] == ["alpha-v2", "beta"]
            await client.post("/web/settings/models/default", data={"_csrf": token, **target})
            assert (await models())[0].is_default
            active = "/web/settings/models/active"
            await second.post(active, data={"_csrf": await _csrf(second, PAGE), **target, "active": "0"})
            assert (await models())[0].is_active
            await client.post(active, data={"_csrf": token, **target, "active": "0"})
            disabled, enabled = await models()
            assert not disabled.is_active and not disabled.is_default and enabled.is_active
            chat = await client.get("/web/chat")
            assert 'data-model-search="alpha ' not in chat.text and 'data-model-search="beta ' in chat.text
            await client.post(active, data={"_csrf": token, **target, "active": "1"})
            assert (await models())[0].is_active
            await client.post("/chat/model", data={"_csrf": token, "model_id": str(second_model.id)})
            response = await client.post(
                "/web/settings/agent",
                data={
                    "_csrf": token,
                    "parameters_only": "yes",
                    "agent_temperature": "0",
                    "agent_max_tokens": "512",
                    "agent_system_prompt": "Short",
                    "conversation": "task:8",
                },
                follow_redirects=False,
            )
            assert response.headers["location"] == "/chat?conversation=task%3A8&embedded=0"
            tenant = await tenants.get(id=tenant_id)
            assert tenant.agent_model_id == second_model.id
            assert (tenant.agent_temperature, tenant.agent_max_tokens, tenant.agent_system_prompt) == (0, 512, "Short")
            chat = await client.get("/web/chat")
            assert 'data-model-search="alpha ' in chat.text and chat.text.count('data-health="unknown"') == 2
            assert 'name="agent_temperature"' in chat.text
        finally:
            await tenants.update_by_id(tenant_id, agent_model_id=None)
            async with async_session_maker() as session, session.begin():
                for table in (LLMModel, LLMProvider, LLMCatalog):
                    await session.execute(delete(table).where(table.owner_user_id == owner.id))
            for user in (other, owner):
                if user:
                    await purge_account(user.id)
