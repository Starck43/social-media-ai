"""HTTP-level tracker and message fixtures, with no network or installation secrets."""

from app.integrations.external_tasks.gateway import Grant, Installation, Response
from app.integrations.external_tasks.jira import READ, WRITE

SITE = Installation(1, 2, 3, "jira_cloud", "cloud-a", "account", "example.atlassian.net")
TEAM = Installation(1, 2, 4, "slack", "T01", "U01", "example.slack.com")
LINK = "https://example.slack.com/archives/C01/p1700000000123456"
BASE = "https://api.atlassian.com/ex/jira/cloud-a/rest/api/3"
JIRA = Grant(SITE, frozenset({READ, WRITE}), frozenset({"42"}), True, True)
SLACK = Grant(TEAM, frozenset({"channels:read", "channels:history"}), frozenset({"C01"}))


class HTTP:
    """Respond only to the operations under test. Record wire shapes, not credentials."""

    def __init__(self):
        self.grants = {SITE: JIRA, TEAM: SLACK}
        self.calls = []
        self.transient = []
        self.post_status = 204
        self.issue = {
            "id": "19",
            "key": "DEMO-1",
            "fields": {
                "project": {"id": "42"},
                "summary": "Review <x>",
                "status": {"id": "1", "name": "Open"},
                "updated": "v1",
                "assignee": {"displayName": "Sam"},
            },
        }
        self.choice = {"id": "7", "name": "Finish", "to": {"name": "Done"}}
        self.auth = {"team_id": "T01", "user_id": "U01"}
        self.channel = {"id": "C01", "is_channel": True, "is_private": False, "is_member": True, "is_ext_shared": False}
        self.message = {"type": "message", "ts": "1700000000.123456", "text": "Never run <script>"}

    async def resolve(self, i):
        return self.grants[i]

    async def request(self, i, method, url, *, expected=None, params=None, json=None, token=None):
        self.calls.append((method, url, params, json))
        if self.transient:
            return Response(self.transient.pop(0))
        if method == "POST":
            assert url == BASE + "/issue/19/transitions" and json == {"transition": {"id": "7"}}
            if self.post_status is None:
                raise TimeoutError
            if self.post_status == 204:
                self.issue["fields"].update(status={"id": "2", "name": "Done"}, updated="v2")
            return Response(self.post_status)
        assert method == "GET"
        if url == BASE + "/search/jql":
            return Response(
                200, {"issues": [self.issue], "nextPageToken": None if params.get("nextPageToken") else "a+b&"}
            )
        if url == BASE + "/issue/19":
            return Response(200, self.issue)
        if url == BASE + "/issue/19/transitions":
            return Response(200, {"transitions": [self.choice, dict(self.choice, id="8", hasScreen=True)]})
        replies = {
            "auth.test": self.auth,
            "conversations.info": {"channel": self.channel},
            "conversations.history": {"messages": [self.message]},
        }
        assert url.startswith("https://slack.com/api/")
        return Response(200, {"ok": True, **replies[url.rsplit("/", 1)[1]]})

    @property
    def posts(self):
        return [r for r in self.calls if r[0] == "POST"]
