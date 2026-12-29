"""Offline Chromium with real IndexedDB and a synthetic picker backed by sandboxed OPFS."""

from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, environment

__source_only__ = True

ORIGIN = "https://fixture.test"
PAGE = ORIGIN + "/web/browser-folders"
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

    def __init__(self):
        self.viewer = {"user_id": 11, "tenant_id": 22}
        self.row = None
        self.calls = []
        self.starts = []
        self.lose_start = False
        self.lease = ""
        self.conflict = False
        self.template = environment().get_template("web/browser_folders.html")

    def route(self, route):
        request = route.request
        assert request.url.startswith(ORIGIN + "/")
        path = urlsplit(request.url).path
        if path.startswith("/static/"):
            return route.fulfill(path=ROOT / "app" / path.lstrip("/"))
        if path == "/chat":
            return route.fulfill(
                content_type="text/html",
                body='<a target="_blank" rel="opener" href="/web/browser-folders?task_id=7&draft=1">Open</a>',
            )
        if path == "/web/browser-folders":
            body = self.template.render(
                static_v=lambda name: "/static/" + name,
                csrf="unit",
                browser_user_id=self.viewer["user_id"],
                browser_tenant_id=self.viewer["tenant_id"],
                browser_folder_id="",
                browser_task_id=7,
            )
            return route.fulfill(
                content_type="text/html; charset=utf-8", headers={"Content-Security-Policy": CSP}, body=body
            )
        assert request.url == ORIGIN + path and path.startswith("/web/browser-folders/")
        action = path.rsplit("/", 1)[1]
        if action == "status":
            assert request.method == "GET" and request.post_data is None
            return route.fulfill(json={**self.viewer, "items": [self.row] if self.row else []})
        assert request.method == "POST"
        form = parse_qs(request.post_data, strict_parsing=True)
        folder = form["folder_id"][0]
        assert UUID(folder).version == 4
        assert form.pop("_csrf") == ["unit"]
        assert form.pop("user_id") == [str(self.viewer["user_id"])]
        assert form.pop("tenant_id") == [str(self.viewer["tenant_id"])]
        assert form.pop("folder_id") == [folder] and form.pop("task_id") == ["7"]
        self.calls.append(action)
        if action == "start":
            self.starts.append(folder)
            if self.lose_start:
                assert not form
                return route.abort("failed")
            self.lease = f"{len(self.calls):064x}"
            self.row = dict(folder_id=folder, state="running", task_id=7, processed=0)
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


def test_resume_refresh_reuse_and_reviewed_draft():
    with workspace() as (context, server):
        chat = context.new_page()
        chat.goto(ORIGIN + "/chat")
        chat.evaluate("""() => {
            window.received = [];
            window.onmessage = event => {
                window.received.push(event.data);
                event.source.postMessage({type: 'browser-folder-draft-accepted'}, event.origin);
            };
        }""")
        with chat.expect_popup() as opened:
            chat.get_by_text("Open").click()
        page = opened.value
        page.evaluate("""async () => {
            await write('first.md', '<img src=x> Только секрет ' + 'я'.repeat(600));
            await write('last.txt', 'ещё один секрет');
            await write('oversize.txt', 'x'.repeat(524289));
            await write('.private.txt', 'секрет');
            await write('photo.png', 'секрет');
        }""")
        # Park the second read, independent of filesystem enumeration order.
        page.evaluate("""async () => {
            const dir = await navigator.storage.getDirectory();
            for await (const name of dir.keys()) {
                if (['first.md','last.txt'].includes(name)) window.hold = name;
            }
        }""")
        expect(page.locator("#choose")).to_be_enabled()
        page.keyboard.press("Tab")
        expect(page.locator("#choose")).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.locator("html")).to_have_attribute("data-held", "true")
        held = page.evaluate("window.hold")
        page.locator("#pause").click()
        expect(page.locator("#progress")).to_contain_text("Приостановлено")
        assert server.row["processed"] == 1
        page.reload()
        page.locator("#scan").click()
        expect(page.locator("#progress")).to_contain_text("Индекс готов")
        assert page.evaluate("window.reads") == [held]
        page.evaluate("""async () => {
            await write('new.txt', 'секрет');
            await (await navigator.storage.getDirectory()).removeEntry('last.txt');
        }""")
        page.locator("#scan").click()
        expect(page.locator("#notice")).to_contain_text("Без изменений: 1")
        assert page.evaluate("window.reads") == [held, "new.txt"]
        page.locator("#query").fill("СЕКРЕТ")
        page.locator("#query").press("Enter")
        expect(page.locator("article")).to_have_count(2)
        assert page.locator("article h3").all_text_contents() == ["first.md", "new.txt"]
        expect(page.locator("article img")).to_have_count(0)
        assert chat.evaluate("window.received") == []
        for width, theme in [(1200, "light"), (320, "dark")]:
            page.set_viewport_size({"width": width, "height": 740})
            page.emulate_media(color_scheme=theme)
            expect(page.locator("html.dark")).to_have_count(int(theme == "dark"))
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        text = page.locator("article p").first.text_content()
        assert len(text) == 480
        page.get_by_text("Вставить фрагмент в черновик").first.click()
        expect(page.locator("#matches")).to_contain_text("вставлен")
        assert chat.evaluate("window.received") == [
            {"type": "browser-folder-draft", "text": text, **server.viewer, "task_id": 7}
        ]
        assert server.calls == ["start", "pause", "start", "complete", "start", "complete"]
        page.locator("#remove").click()
        page.keyboard.press("Escape")
        expect(page.locator("#remove")).to_be_focused()
        page.locator("#remove").click()
        page.locator("[data-confirm-accept]").click()
        expect(page.locator("#notice")).to_contain_text("Папка удалена")
        expect(page.locator("#folder")).to_be_hidden()
        assert server.calls[-1] == "remove"
        counts = page.evaluate("""async () => {
            const info = (await indexedDB.databases())[0];
            const db = await new Promise(resolve => {
                const req = indexedDB.open(info.name);
                req.onsuccess = () => resolve(req.result);
            });
            return Promise.all(Array.from(db.objectStoreNames, name => new Promise(resolve => {
                const req = db.transaction(name).objectStore(name).count();
                req.onsuccess = () => resolve(req.result);
            })));
        }""")
        assert counts == [0, 0]


def test_lost_lease_permission_and_identity_isolation():
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        page.evaluate("async () => { await write('test.txt', 'secret'); window.hold = 'test.txt'; }")
        page.locator("#choose").click()
        expect(page.locator("html")).to_have_attribute("data-held", "true")
        server.conflict = True
        page.evaluate("window.beat()")
        expect(page.locator("#progress")).to_contain_text("Приостановлено")
        assert server.calls == ["start", "heartbeat", "pause"]
        page.evaluate("window.release(); window.blocked = true;")
        page.locator("#scan").click()
        expect(page.locator("#notice")).to_contain_text("Разрешите чтение")
        assert server.calls[-2:] == ["start", "pause"]
        page.evaluate("window.blocked = false; window.hold = '';")
        page.locator("#scan").click()
        expect(page.locator("#progress")).to_contain_text("Индекс готов")
        assert page.evaluate("window.reads") == ["test.txt", "test.txt"]
        server.viewer["user_id"] += 1
        page.locator("#query").fill("secret")
        page.locator("#query").press("Enter")
        expect(page.locator("#notice")).to_contain_text("изменился доступ")
        expect(page.locator("article")).to_have_count(0)
        page.reload()
        expect(page.locator("#progress")).to_contain_text("в том браузере")
        expect(page.locator("#search")).to_be_hidden()
        server.viewer["user_id"] -= 1
        server.row = None
        page.reload()
        expect(page.locator("#folder-name")).to_contain_text("Недоступная папка")
        expect(page.locator("#search")).to_be_hidden()
        page.locator("#remove").click()
        page.locator("[data-confirm-accept]").click()
        expect(page.locator("#notice")).to_contain_text("Папка удалена")
        assert "remove" not in server.calls
        page.add_init_script(
            "Object.defineProperty(window, 'showDirectoryPicker', {value: undefined, writable: false})"
        )
        page.reload()
        expect(page.locator("#notice")).to_contain_text("Chrome или Edge")
        expect(page.locator("#choose")).to_be_disabled()


def test_two_stale_pickers_share_one_run_and_removed_handle_cannot_resume():
    with workspace() as (context, server):
        first, other = context.new_page(), context.new_page()
        for page in (first, other):
            page.goto(PAGE)
            expect(page.locator("#choose")).to_be_enabled()
            expect(page.locator("#folders button")).to_have_count(0)
        first.evaluate("async () => { await write('shared.md', 'text'); window.hold = 'shared.md'; }")
        first.locator("#choose").click()
        expect(first.locator("html")).to_have_attribute("data-held", "true")
        original = server.row["folder_id"]
        # The first tab still holds the file read, but not the identity reservation.
        other.locator("#choose").click()
        expect(other.locator("#notice")).to_contain_text("в другой вкладке")
        expect(other.locator("#folders button")).to_have_count(1)
        assert server.calls == ["start"] and server.row["folder_id"] == original
        assert other.evaluate("window.reads") == []
        first.evaluate("window.release()")
        expect(first.locator("#progress")).to_contain_text("Индекс готов")
        other.locator("#reload").click()
        expect(other.locator("#scan")).to_be_visible()
        first.locator("#remove").click()
        first.locator("[data-confirm-accept]").click()
        expect(first.locator("#notice")).to_contain_text("Папка удалена")
        other.locator("#scan").click()
        expect(other.locator("#notice")).to_contain_text("Запись папки изменилась")
        assert server.calls == ["start", "complete", "remove"] and server.row is None
        other.locator("#choose").click()
        expect(other.locator("#notice")).to_contain_text("Индекс готов")
        assert server.row["folder_id"] != original and other.evaluate("window.reads") == ["shared.md"]


def test_first_permission_denial_is_resumable_without_another_picker():
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        page.evaluate("async () => { await write('retry.md', 'text'); window.blocked = true; }")
        page.locator("#choose").click()
        expect(page.locator("#notice")).to_contain_text("Разрешите чтение")
        assert server.calls == ["start", "pause"] and page.evaluate("window.reads") == []
        original = server.row["folder_id"]
        page.reload()
        expect(page.locator("#scan")).to_have_text("Продолжить")
        page.locator("#scan").click()
        expect(page.locator("#progress")).to_contain_text("Индекс готов")
        assert server.calls == ["start", "pause", "start", "complete"]
        assert server.row["folder_id"] == original and page.evaluate("window.reads") == ["retry.md"]


def test_unconfirmed_start_reuses_first_uuid_even_when_status_lags():
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        page.evaluate("write('retry.md', 'text')")
        server.lose_start = True
        page.locator("#choose").click()
        expect(page.locator("#notice")).to_contain_text("Нет связи")
        (original,) = server.starts
        assert server.row is None and page.evaluate("window.reads") == []
        page.reload()
        expect(page.locator("#progress")).to_contain_text("Запуск не подтверждён")
        expect(page.locator("#folder-name")).to_contain_text("Недоступная папка")
        expect(page.locator("#search")).to_be_hidden()
        expect(page.locator("#scan")).to_be_hidden()
        expect(page.locator("#remove")).to_be_hidden()
        # A stale control must not bypass the lock-time check of the unresolved reservation.
        page.locator("#remove").evaluate("el => el.click()")
        page.locator("[data-confirm-accept]").click()
        expect(page.locator("#notice")).to_contain_text("Запись папки изменилась")
        expect(page.locator("#remove")).to_be_hidden()
        server.lose_start = False
        page.locator("#choose").click()
        expect(page.locator("#notice")).to_contain_text("Индекс готов")
        assert server.starts == [original, original]
        expect(page.locator("#folders button")).to_have_count(1)


def test_late_status_settles_pending_identity_before_remote_removal():
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        server.lose_start = True
        page.locator("#choose").click()
        expect(page.locator("#notice")).to_contain_text("Нет связи")
        (original,) = server.starts
        server.row = dict(folder_id=original, state="paused", task_id=7, processed=0)
        page.locator("#reload").click()
        expect(page.locator("#scan")).to_be_visible()
        expect(page.locator("#remove")).to_be_visible()
        server.row = None
        server.lose_start = False
        page.locator("#scan").click()
        expect(page.locator("#notice")).to_contain_text("Запись папки изменилась")
        assert server.starts == [original]
        page.locator("#choose").click()
        expect(page.locator("#notice")).to_contain_text("Индекс готов")
        assert len(server.starts) == 2 and server.starts[1] != original
