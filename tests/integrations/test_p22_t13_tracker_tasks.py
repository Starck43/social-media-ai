"""P22-T13 HTTP contract doubles. No database, credentials, ASGI or network."""

from asyncio import run
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from jinja2 import Environment, FileSystemLoader

from app.integrations.external_tasks.contract import ExternalTaskError, ProviderConflict, ProviderUnavailable
from app.integrations.external_tasks.jira import READ, JiraAdapter
from app.integrations.external_tasks.slack import SlackContext
from app.integrations.external_tasks.worklist import JiraTasks
from tests.shared.tracker_http import HTTP, JIRA, LINK, SITE, SLACK, TEAM


class Ledger:
    async def preview_command(self, **kwargs):
        self.command = dict(kwargs, tenant_id=1, actor_user_id=2, id=90, state="previewed", payload_hash="digest")
        return self.command

    async def get_command(self, identifier):
        assert identifier == 90
        return self.command

    async def approve_command(self, identifier, *, expected_payload_hash):
        assert expected_payload_hash == self.command["payload_hash"]
        self.command["state"] = "approved"

    async def execute_command(self, identifier, *, adapter):
        assert self.command["state"] == "approved"
        key = self.command["target_refs"][0]
        receipts = await adapter(SimpleNamespace(**self.command), [SimpleNamespace(id=100, target_ref=key)])
        assert receipts == {key: "jira:90:100"}
        self.command["state"] = "succeeded"
        return self.command


def setup_window():
    http = HTTP()
    adapter = JiraAdapter(http, JIRA)
    return http, JiraTasks(adapter, Ledger()), adapter.ref("19")


def test_tasks_page_cursor_and_confirmed_move_refresh():
    http, window, ref = setup_window()
    http.transient = [503]
    page = run(window.adapter.list_tasks(3, limit=1))
    assert page.items[0].ref == ref and page.next_cursor == "a+b&"
    assert http.calls[0] == http.calls[1]
    params = http.calls[0][2]
    assert "assignee = currentUser() AND project in (42)" in params["jql"]
    assert params["maxResults"] == 1 and "description" not in params["fields"]
    assert run(window.adapter.list_tasks(3, cursor=page.next_cursor)).next_cursor is None
    assert http.calls[-1][2]["nextPageToken"] == "a+b&"
    detail, options = run(window.open(ref))
    assert [t.code for t in options] == ["7"]
    preview = run(window.preview(ref, "7", detail.conflict_token))
    assert window.ledger.command["target_refs"] == ["external:3:cloud-a:19"]
    assert "Review" not in repr(window.ledger.command)
    assert not http.posts
    assert run(window.submit(ref, preview["id"], preview["hash"])).status == "Done"
    assert len(http.posts) == 1
    with pytest.raises(ExternalTaskError):
        run(window.submit(ref, 90, "digest"))
    assert len(http.posts) == 1


@pytest.mark.parametrize("change", ["consent", "release", "write", "hash", "actor", "workflow", "stale", "revoked"])
def test_authority_rechecked_between_preview_and_approval(change):
    http, window, ref = setup_window()
    run(window.preview(ref, "7", run(window.open(ref))[0].conflict_token))
    if change == "consent":
        http.grants[SITE] = replace(JIRA, consent=False)
    elif change == "release":
        http.grants[SITE] = replace(JIRA, released=False)
    elif change == "write":
        http.grants[SITE] = replace(JIRA, scopes=frozenset({READ}))
    elif change == "actor":
        window.ledger.command["actor_user_id"] = 5
    elif change == "workflow":
        http.choice["to"]["name"] = "Rejected"
    elif change == "stale":
        http.issue["fields"]["updated"] = "v3"
    elif change == "revoked":
        http.transient = [403]
    with pytest.raises(ExternalTaskError):
        run(window.submit(ref, 90, "other" if change == "hash" else "digest"))
    assert not http.posts


@pytest.mark.parametrize(
    "status,expected",
    [(None, TimeoutError), (503, TimeoutError), (202, TimeoutError), (409, ProviderConflict), (403, ExternalTaskError)],
)
def test_never_retry_post(status, expected):
    http, window, ref = setup_window()
    http.post_status = status
    run(window.preview(ref, "7", run(window.open(ref))[0].conflict_token))
    with pytest.raises(expected):
        run(window.submit(ref, 90, "digest"))
    assert len(http.posts) == 1


def test_restricted_project_and_equal_display_names_are_not_fallbacks():
    http, window, ref = setup_window()
    for other in (replace(SITE, namespace="cloud-b"), replace(SITE, connection_id=5)):
        foreign = JiraAdapter(http, replace(JIRA, installation=other)).ref("19")
        assert foreign != ref
        with pytest.raises(ExternalTaskError):
            run(window.open(foreign))
    assert not http.calls
    http.transient = [429]
    assert run(window.adapter.list_tasks(3)).error_code == "provider_rate_limited"
    assert len(http.calls) == 1
    http.issue["fields"]["project"]["id"] = "999"
    page = run(window.adapter.list_tasks(3))
    assert not page.items and page.availability == "reauth_required"
    with pytest.raises(ProviderUnavailable):
        run(window.open(ref))


def test_exact_slack_read_and_escaped_tasks_controls():
    http, window, ref = setup_window()
    message = run(SlackContext(http, TEAM).resolve(LINK))
    assert message.ref.key == "slack:T01:C01:1700000000.123456"
    assert "Never" not in repr(message)
    assert http.calls[-1] == (
        "GET",
        "https://slack.com/api/conversations.history",
        dict(channel="C01", oldest=message.ref.ts, latest=message.ref.ts, inclusive="true", limit=1),
        None,
    )
    env = Environment(loader=FileSystemLoader(Path("app/web/templates/web")), autoescape=True)
    view = env.get_template("_task_tracker.html")
    tracker = dict(slack=[TEAM], jira=[SITE], selected=SITE, can_link=True)
    page = run(window.adapter.list_tasks(3))
    html = view.render(tracker=dict(tracker, page=page), can_create=True, _status="open", csrf="CSRF")
    assert "Review &lt;x&gt;" in html and "a%2Bb%26" in html and 'value="followup"' in html
    issue, options = run(window.open(ref))
    html = view.render(
        tracker=dict(tracker, issue=issue, options=options, messages=[message]), can_create=True, csrf="CSRF"
    )
    assert 'value="link"' in html and 'value="transition"' in html and 'value="followup"' not in html
    assert "&lt;script&gt;" in html and "<script>" not in html and ref.key in html
    assert not http.posts


@pytest.mark.parametrize(
    "bad", ["http://example.slack.com", "https://other.slack.com", "https://example.slack.com@other.invalid"]
)
def test_untrusted_permalink_not_fetched(bad):
    http = HTTP()
    with pytest.raises(ExternalTaskError):
        run(SlackContext(http, TEAM).resolve(LINK.replace("https://example.slack.com", bad)))
    assert not http.calls


@pytest.mark.parametrize(
    "change", ["user", "team", "bot", "member", "shared", "private", "channel", "timestamp", "reply", "revoked"]
)
def test_no_slack_content_after_permission_or_context_change(change):
    http = HTTP()
    slack = SlackContext(http, TEAM)
    assert run(slack.resolve(LINK)).text
    http.calls.clear()
    if change == "user":
        http.auth["user_id"] = "U02"
    if change == "team":
        http.auth["team_id"] = "T02"
    if change == "bot":
        http.auth["bot_id"] = "B01"
    if change == "member":
        http.channel["is_member"] = False
    if change == "shared":
        http.channel["is_ext_shared"] = True
    if change == "private":
        http.channel["is_private"] = True
    if change == "channel":
        http.grants[TEAM] = replace(SLACK, resources=frozenset({"C02"}))
    if change == "timestamp":
        http.message["ts"] = "1700000000.123455"
    if change == "reply":
        http.message["thread_ts"] = "1700000000.000000"
    if change == "revoked":
        http.transient = [401]
    with pytest.raises(ProviderUnavailable):
        run(slack.resolve(LINK))
    if change not in {"timestamp", "reply"}:
        assert not any("history" in url for _, url, _, _ in http.calls)
    assert not http.posts


def test_private_channel_separate_consent():
    http = HTTP()
    http.channel["is_private"] = True
    http.grants[TEAM] = replace(SLACK, scopes=frozenset({"groups:history", "groups:read"}))
    assert run(SlackContext(http, TEAM).resolve(LINK)).ref.channel == "C01"
