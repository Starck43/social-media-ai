"""Social profile projection and separation of OAuth states from local challenges."""

import socket
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.services.auth import social_login


@pytest.mark.parametrize("echo", ["", "private-access", "private-secret", "private-code"])
async def test_google_normalizes_optional_name_and_never_persists_credentials(monkeypatch, echo):
    monkeypatch.setattr(social_login.settings, "PUBLIC_BASE_URL", "https://testserver")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_ID", "test-client")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_SECRET", "private-secret")
    store = social_login.SocialAuthStateStore()
    start = social_login.start_social_auth(provider_id="google", browser_session_id="browser", store=store)
    query = parse_qs(urlsplit(start).query)
    assert query["scope"] == ["openid email profile"]
    picture = "https://lh3.googleusercontent.com/a-/portrait" + echo + "=s96-c"

    def respond(request):
        if request.url.host == "oauth2.googleapis.com":
            assert request.method == "POST"
            return httpx.Response(200, json={"access_token": "private-access"})
        assert request.url.host == "openidconnect.googleapis.com"
        assert request.headers["authorization"] == "Bearer private-access"
        return httpx.Response(
            200,
            json={
                "sub": "google-subject",
                "name": "\u202eЛев\n Николаев " + echo,
                "given_name": "Leon" + echo,
                "picture": picture,
                "email": "owner@example.com",
                "email_verified": True,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        identity, _ = await social_login.exchange_social_identity(
            provider_id="google",
            browser_session_id="browser",
            state=query["state"][0],
            code="private-code",
            cancelled=False,
            store=store,
            http_client=client,
            resolver=lambda _, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
        )
    assert identity.display_name == ("" if echo else "Лев Николаев")
    assert identity.preferred_username == ("owner" if echo else "leon")
    assert identity.google_photo_url == (None if echo else picture)
    assert identity.avatar_id is None and picture not in repr(identity)


async def test_local_challenge_is_not_an_authorization_grant():
    store = social_login.SocialAuthStateStore()
    challenge = store.issue(
        provider_id="google", mode="challenge", browser_session_id="b", redirect_uri="", link_user_id=7
    )
    with pytest.raises(social_login.SocialAuthError, match="invalid_state"):
        await social_login.exchange_social_identity(
            provider_id="google",
            browser_session_id="b",
            state=challenge.state_token,
            code="synthetic",
            cancelled=False,
            store=store,
        )
    with pytest.raises(social_login.SocialAuthError, match="invalid_state"):
        store.consume(challenge.state_token, provider_id="google", browser_session_id="b")


@pytest.mark.parametrize(
    "mode,actor,resume",
    [
        ("challenge", None, None),
        ("reauth", 7, "google"),
        ("reauth", 7, "unknown"),
        ("reauth", None, "yandex"),
        ("link", 7, None),
        ("login", 7, None),
    ],
)
def test_actor_and_provider_requirements(mode, actor, resume):
    with pytest.raises(social_login.SocialAuthError, match="invalid_state"):
        social_login.SocialAuthStateStore().issue(
            provider_id="google",
            mode=mode,
            browser_session_id="b",
            redirect_uri="",
            link_user_id=actor,
            resume_provider_id=resume,
        )
