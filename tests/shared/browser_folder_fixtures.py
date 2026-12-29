"""Offline Chromium with real IndexedDB and a synthetic picker backed by sandboxed OPFS."""

from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from playwright.sync_api import sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, environment

ORIGIN = "https://fixture.test"
PAGE = ORIGIN + "/web/tasks/7"
CSP = "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
PICKER = """
if (typeof FileSystemHandle !== "undefined") {
    window.reads = [];
    window.write = async (name, text) => {
        const root = await navigator.storage.getDirectory();
        const file = await root.getFileHandle(name, {create: true});
        const writer = await file.createWritable();
        await writer.write(text);
        await writer.close();
    };
    window.showDirectoryPicker = async options => {
        if (options.mode !== 'read') throw Error('Read-only picker required');
        return navigator.storage.getDirectory();
    };
    FileSystemHandle.prototype.queryPermission = FileSystemHandle.prototype.requestPermission = async options => {
        if (options.mode !== 'read') throw Error('Read-only permission required');
        return window.blocked ? 'denied' : 'granted';
    };
    const read = File.prototype.arrayBuffer;
    File.prototype.arrayBuffer = async function () {
        window.reads.push(this.name);
        if (this.name === window.hold) {
            document.documentElement.dataset.held = 'true';
            await new Promise(resolve => window.release = resolve);
        }
        return read.call(this);
    };
    const interval = window.setInterval;
    window.setInterval = (callback, delay) => {
        if (delay === 20000) window.beat = callback;
        return interval(callback, delay);
    };
}
"""


class Progress:
    """Only the external HTTP boundary is simulated. Reject extra fields on every operation."""

    def __init__(self, *, task_id=7, csrf="unit", user_id=11, tenant_id=22):
        self.csrf = csrf
        self.task_id = task_id
        self.viewer = {"user_id": user_id, "tenant_id": tenant_id}
        self.row = None
        self.calls = []
        self.starts = []
        self.lose_start = False
        self.lease = ""
        self.conflict = False
        self.template = environment().from_string("""
            <!doctype html>
            <html lang="ru"><head>
                <meta name="viewport" content="width=device-width, initial-scale=1">
                <link rel="stylesheet" href="/static/css/theme.css">
                <link rel="stylesheet" href="/static/css/ui.css">
                <link rel="stylesheet" href="/static/css/shell.css">
                <script src="/static/js/theme.js"></script>
                <script src="/static/js/shell.js"></script>
                <script defer src="/static/js/ui-confirm.js"></script>
            </head><body class="ui-shell">
                <button data-browser-folder data-browser-task="7">Open</button>
                {% include "web/_browser_folder_dialog.html" %}
                {% set confirm_css_external = true %}
                {% include "web/_confirm.html" %}
            </body></html>
        """)

    def route(self, route):
        request = route.request
        assert request.url.startswith(ORIGIN + "/")
        path = urlsplit(request.url).path
        if path.startswith("/static/"):
            return route.fulfill(path=ROOT / "app" / path.lstrip("/"))
        if path == "/web/tasks/7":
            body = self.template.render(
                static_v=lambda name: "/static/" + name,
                csrf="unit",
                user={"id": self.viewer["user_id"]},
                tenant={"id": self.viewer["tenant_id"]},
                section="tasks",
            )
            return route.fulfill(
                content_type="text/html; charset=utf-8", headers={"Content-Security-Policy": CSP}, body=body
            )
        assert path.startswith("/web/browser-folders/")
        action = path.rsplit("/", 1)[1]
        if action == "selection-context":
            assert request.url == ORIGIN + path and request.method == "GET" and request.post_data is None
            return route.fulfill(json=self.viewer)
        if action == "status":
            assert request.url == ORIGIN + path + f"?task_id={self.task_id}"
            assert request.method == "GET" and request.post_data is None
            return route.fulfill(json={**self.viewer, "items": [self.row] if self.row else [], "can_start": True})
        assert request.url == ORIGIN + path and request.method == "POST"
        form = parse_qs(request.post_data, strict_parsing=True)
        folder = form["folder_id"][0]
        assert UUID(folder).version == 4
        assert form.pop("_csrf") == [self.csrf]
        assert form.pop("user_id") == [str(self.viewer["user_id"])]
        assert form.pop("tenant_id") == [str(self.viewer["tenant_id"])]
        assert form.pop("folder_id") == [folder] and form.pop("task_id") == [str(self.task_id)]
        self.calls.append(action)
        if action == "start":
            self.starts.append(folder)
            if self.lose_start:
                assert not form
                return route.abort("failed")
            self.lease = f"{len(self.calls):064x}"
            self.row = dict(folder_id=folder, state="running", task_id=self.task_id, processed=0)
        elif action == "remove":
            self.row = None
        else:
            assert self.row["folder_id"] == folder
            assert form.pop("lease") == [self.lease]
            count = form.pop("processed")
            assert len(count) == 1
            self.row["processed"] = int(count[0])
            self.row["state"] = {"heartbeat": "running", "pause": "paused", "complete": "complete"}[action]
            if self.conflict and action == "heartbeat":
                assert not form
                return route.fulfill(status=409)
        assert not form
        row = self.row or dict(state="removed", processed=0)
        return route.fulfill(
            json={
                "state": row["state"],
                "processed": row["processed"],
                "lease": self.lease if row["state"] == "running" else "",
            }
        )


@contextmanager
def workspace():
    server = Progress()
    errors = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 1200, "height": 800})
        context.set_default_timeout(5000)
        context.route("**/*", server.route)
        context.add_init_script(PICKER)
        context.on("weberror", lambda error: errors.append(str(error.error)))
        context.on(
            "console",
            lambda message: errors.append(message.text) if "Content Security Policy" in message.text else None,
        )
        try:
            yield context, server
            assert not errors, errors
        finally:
            browser.close()


def open_folder(page):
    page.evaluate("""() => {
        window.received = [];
        BrowserFolders.open({task: 7, insert: value => { window.received.push(value); return true; }});
    }""")
