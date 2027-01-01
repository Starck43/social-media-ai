"""No provider network. Verify least-privilege Gmail profile/header requests."""

import asyncio
from dataclasses import asdict

import httpx
import pytest

from app.integrations.email import gmail_api

__source_only__ = True


@pytest.fixture
def google(monkeypatch):
    original = httpx.AsyncClient

    def install(handler):
        requests = []

        def capture(request):
            requests.append(request)
            assert request.url.scheme == "https"
            assert request.url.host == "gmail.googleapis.com"
            assert request.method == "GET"
            assert request.headers["authorization"] == "Bearer fixture-token"
            assert request.content == b""
            return handler(request)

        def client(*args, **kwargs):
            assert kwargs["follow_redirects"] is False
            assert kwargs["trust_env"] is False
            return original(*args, **kwargs, transport=httpx.MockTransport(capture))

        monkeypatch.setattr(gmail_api.httpx, "AsyncClient", client)
        return requests

    return install


def test_verify_reads_the_gmail_profile_only(google):
    requests = google(lambda r: httpx.Response(200, json={"emailAddress": "Fixture@corp.example"}))
    assert asyncio.run(gmail_api.verify_gmail_account("fixture-token")) == "fixture@corp.example"
    assert gmail_api.GMAIL_SCOPE == "https://www.googleapis.com/auth/gmail.metadata"
    assert [request.url.path for request in requests] == ["/gmail/v1/users/me/profile"]
    assert dict(requests[0].url.params) == {"fields": "emailAddress"}


def test_narrow_metadata_no_content_no_search_no_pagination(google):
    base = "/gmail/v1/users/me/"

    def respond(request):
        path = request.url.path
        if path.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": "Fixture@corp.example"})
        if path == base + "messages":
            assert dict(request.url.params) == {
                "labelIds": "INBOX",
                "maxResults": "2",
                "fields": "messages(id,threadId)",
            }
            return httpx.Response(200, json={"messages": [{"id": "m1", "threadId": "t1"}], "nextPageToken": "ignored"})
        assert request.url.params.get("format") == "metadata"
        assert request.url.params.get("fields") == "id,threadId,payload(headers(name,value))"
        assert request.url.params.get_list("metadataHeaders") == ["From", "Subject", "Date"]
        return httpx.Response(
            200,
            json={
                "id": "m1",
                "threadId": "t1",
                "snippet": "private snippet",
                "payload": {
                    "body": {"data": "private body"},
                    "headers": [
                        {"name": "Subject", "value": "Approval\r\n  requested"},
                        {"name": "To", "value": "private recipient"},
                        {"name": "Message-ID", "value": "private ID"},
                        {"name": "X-Not-Requested", "value": "private header"},
                        {"name": "From", "value": "sender@fixture.invalid"},
                    ],
                },
            },
        )

    requests = google(respond)
    (message,) = asyncio.run(
        gmail_api.read_gmail_headers("fixture-token", expected_email="fixture@corp.example", limit=2)
    )
    assert [request.url.path for request in requests] == [base + "profile", base + "messages", base + "messages/m1"]
    assert message.subject == "Approval requested"
    assert message.from_header == "sender@fixture.invalid"
    assert message.thread_id == "t1"
    assert "private" not in str(asdict(message))


def test_other_mailbox_is_rejected_before_listing(google):
    requests = google(lambda r: httpx.Response(200, json={"emailAddress": "other@corp.example"}))
    with pytest.raises(gmail_api.GmailAPIError, match="^gmail_account_mismatch$"):
        asyncio.run(gmail_api.read_gmail_headers("fixture-token", expected_email="fixture@corp.example"))
    assert [request.url.path for request in requests] == ["/gmail/v1/users/me/profile"]


@pytest.mark.parametrize("malicious_id", ["../other", "a%2fb", "https://example.test/target", "A" * 129, 1])
def test_provider_message_ids_cannot_change_endpoint(google, malicious_id):
    requests = google(
        lambda r: httpx.Response(
            200,
            json=(
                {"emailAddress": "fixture@corp.example"}
                if r.url.path.endswith("profile")
                else {"messages": [{"id": malicious_id, "threadId": "safe"}]}
            ),
        )
    )
    with pytest.raises(gmail_api.GmailAPIError, match="^gmail_invalid_response$"):
        asyncio.run(gmail_api.read_gmail_headers("fixture-token", expected_email="fixture@corp.example"))
    assert len(requests) == 2


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (302, "gmail_unavailable"),
        (401, "gmail_reauth_required"),
        (403, "gmail_access_denied"),
        (429, "gmail_rate_limited"),
        (503, "gmail_unavailable"),
    ],
)
def test_redirect_never_followed_and_errors_never_echo_response(google, status, code):
    requests = google(
        lambda r: httpx.Response(
            status, content=b"fictional-sensitive-error", headers={"Location": "https://other.test/"}
        )
    )
    with pytest.raises(gmail_api.GmailAPIError, match=f"^{code}$"):
        asyncio.run(gmail_api.verify_gmail_account("fixture-token"))
    assert len(requests) == 1


@pytest.mark.parametrize("body", [b"{", b"[]", b'{"emailAddress": "' + b"x" * 65536 + b'"}'])
def test_payload_size_and_type_are_bounded(google, body):
    google(lambda r: httpx.Response(200, content=body))
    with pytest.raises(gmail_api.GmailAPIError, match="^gmail_invalid_response$"):
        asyncio.run(gmail_api.verify_gmail_account("fixture-token"))


@pytest.mark.parametrize("limit", [0, -1, 51, True, "1"])
def test_invalid_limit_never_uses_network(google, limit):
    requests = google(lambda r: pytest.fail("invalid limit was sent to Google"))
    with pytest.raises(gmail_api.GmailAPIError, match="^gmail_invalid_limit$"):
        asyncio.run(gmail_api.read_gmail_headers("fixture-token", expected_email="fixture@corp.example", limit=limit))
    assert not requests


def test_response_cannot_rebind_message_or_thread(google):
    data = iter(
        [
            {"emailAddress": "fixture@corp.example"},
            {"messages": [{"id": "m1", "threadId": "t1"}]},
            {"id": "m1", "threadId": "t2", "payload": {"headers": []}},
        ]
    )
    google(lambda r: httpx.Response(200, json=next(data)))
    with pytest.raises(gmail_api.GmailAPIError, match="^gmail_invalid_response$"):
        asyncio.run(gmail_api.read_gmail_headers("fixture-token", expected_email="fixture@corp.example"))


@pytest.mark.parametrize("field,reason", [("details", "SERVICE_DISABLED"), ("errors", "accessNotConfigured")])
def test_disabled_service_is_distinct_from_a_denied_grant(google, field, reason):
    google(lambda req: httpx.Response(403, json={"error": {field: [{"reason": reason}], "message": "private"}}))
    with pytest.raises(gmail_api.GmailAPIError, match="^gmail_api_disabled$"):
        asyncio.run(gmail_api.verify_gmail_account("fixture-token"))
