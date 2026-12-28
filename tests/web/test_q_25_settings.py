"""Real HTTP and PostgreSQL self-service boundaries, synthetic identities only."""

from app.core.hashing import verify_password
from app.models import User
from app.models.managers.tenant_manager import TenantChannelManager
from app.types import WorkspaceRoleType
from tests.web.test_web_settings import PASSWORD, _cleanup, _client, _csrf, _invitee, _login, _register


async def test_account_controls_belong_to_current_user():
    owner = member = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "Q25Owner")
            member = await _invitee("Q25Member", WorkspaceRoleType.VIEWER, tenant_id)
            token = await _csrf(client, "/web/settings?tab=account")
            delete = "/web/settings/account/delete"
            password = "/web/settings/account/password"
            protected = await client.post(delete, data={"_csrf": token, "confirmation": owner.email})
            assert "Удаление недоступно" in protected.text
            assert await User.objects.get(id=owner.id)
            await client.post("/web/logout", data={"_csrf": token})
            assert (await client.get("/web/settings", follow_redirects=False)).status_code == 302
            await _login(client, member.username)
            token = await _csrf(client, "/web/settings?tab=account")
            new = "Synthetic25Example"
            change = dict(current_password=PASSWORD, new_password=new, repeat_password=new, user_id=owner.id)
            assert (await client.post(password, data=change)).status_code == 403
            for invalid in (
                {"current_password": "WrongPassword1"},
                {"repeat_password": "x"},
                {"new_password": "weak", "repeat_password": "weak"},
            ):
                denied = await client.post(password, data={**change, "_csrf": token, **invalid})
                assert 'id="password-error"' in denied.text
                assert new not in denied.text and PASSWORD not in denied.text
                assert verify_password(PASSWORD, (await User.objects.get(id=member.id)).hashed_password)
            result = await client.post(password, data={**change, "_csrf": token})
            assert "Пароль изменён" in result.text and new not in result.text
            assert verify_password(new, (await User.objects.get(id=member.id)).hashed_password)
            assert verify_password(PASSWORD, (await User.objects.get(id=owner.id)).hashed_password)
            assert (await client.post(delete, data={"confirmation": member.email})).status_code == 403
            for wrong in ("", owner.email):
                await client.post(delete, data={"_csrf": token, "confirmation": wrong})
                assert await User.objects.get(id=member.id)
            result = await client.post(
                delete, data={"_csrf": token, "confirmation": member.email, "user_id": owner.id}, follow_redirects=False
            )
            assert result.status_code == 303 and result.headers["location"] == "/login"
            assert not await User.objects.get(id=member.id)
            assert await User.objects.get(id=owner.id)
            assert (
                "login" in (await client.get("/web/settings?tab=account", follow_redirects=False)).headers["location"]
            )
    finally:
        await _cleanup(member, owner)


async def test_personal_notifications_and_workspace_destinations():
    owner = None
    try:
        async with await _client() as client:
            owner, tenant_id = await _register(client, "Q25Tabs")
            account = (await client.get("/web/settings?tab=account")).text
            assert "data-notification-editor" not in account and 'data-confirm-email="' in account
            prefs = (await client.get("/web/settings?tab=notifications")).text
            assert "data-notification-editor" in prefs and 'name="new_password"' not in prefs
            channel = await TenantChannelManager().bind(tenant_id=tenant_id, channel="telegram", chat_id=owner.username)
            old = await client.get("/web/settings?tab=channels", follow_redirects=False)
            assert (
                old.status_code == 302
                and old.headers["location"] == "/web/settings?tab=workspace#settings-digest-targets"
            )
            html = (await client.get(old.headers["location"])).text
            assert 'id="settings-digest-targets"' in html and 'id="settings-plans"' not in html
            assert "Telegram · Личный чат" in html and f"ID чата {channel.chat_id}" in html
            assert "Отправлять сюда" in html and 'href="/web/digests"' in html
    finally:
        await _cleanup(owner)
