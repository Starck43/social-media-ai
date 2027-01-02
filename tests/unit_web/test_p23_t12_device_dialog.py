"""Real Chromium UI, IndexedDB and Web Locks. OPFS replaces the OS picker and HTTP is synthetic."""

from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.shared.browser_folder_fixtures import ORIGIN, PAGE, PICKER, Progress, workspace
from tests.shared.settings_layout_fixtures import ROOT
from tests.unit_web.test_p22_t135_task_context import render

__source_only__ = True


def test_close_keeps_read_alive_then_reopen_recovers_the_same_job():
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        launcher = page.get_by_text("Open", exact=True)
        launcher.click()
        page.evaluate("async () => {await write('slow.md', 'local only'); window.hold='slow.md';}")
        page.locator("[data-bf=choose]").click()
        expect(page.locator("html")).to_have_attribute("data-held", "true")
        page.keyboard.press("Escape")
        expect(launcher).to_be_focused()
        expect(page.locator("[data-browser-body] > *")).to_have_count(0)
        with page.expect_response("**/browser-folders/heartbeat"):
            page.evaluate("window.beat()")
        assert server.calls == ["start", "heartbeat"]
        launcher.click()
        expect(page.locator("[data-bf=pause]")).to_be_visible()
        page.get_by_label("Закрыть поиск").click()
        with page.expect_response("**/browser-folders/complete"):
            page.evaluate("window.release()")
        launcher.click()
        expect(page.locator("[data-bf=progress]")).to_contain_text("Индекс готов")
        assert server.calls == ["start", "heartbeat", "complete"]
        assert page.evaluate("window.reads") == ["slow.md"] and len(context.pages) == 1


@pytest.mark.parametrize("reason", ["sleep", "offline"])
def test_interrupted_read_reconnect_and_recover_scoped_bookmark(reason):
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        page.get_by_text("Open", exact=True).click()
        page.evaluate(
            """async () => {
            await write("a.txt","personal A");
            await write("b.txt","personal B");
            for await (const name of (await navigator.storage.getDirectory()).keys()) window.hold = name;
        }"""
        )
        page.locator("[data-bf=choose]").click()
        expect(page.locator("html")).to_have_attribute("data-held", "true")
        held = page.evaluate("window.hold")
        if reason == "sleep":
            page.evaluate("const now = Date.now(); Date.now = () => now + 91000; window.beat()")
        else:
            page.evaluate("window.dispatchEvent(new Event('offline'))")
        expect(page.locator("[data-bf=progress]")).to_contain_text("Приостановлено")
        assert server.row["processed"] == 1
        page.evaluate("window.release(); window.dispatchEvent(new Event('online'))")
        page.close()
        resumed = context.new_page()
        resumed.goto(PAGE + "?browser_folder=" + server.row["folder_id"])
        expect(resumed.locator("[data-bf=scan]")).to_have_text("Продолжить")
        assert resumed.url == PAGE and server.calls == ["start", "pause"]
        resumed.locator("[data-bf=scan]").click()
        expect(resumed.locator("[data-bf=progress]")).to_contain_text("Индекс готов")
        assert resumed.evaluate("window.reads") == [held]
        assert server.starts == [server.row["folder_id"]] * 2
        assert server.calls == ["start", "pause", "start", "complete"]


@pytest.mark.parametrize("width,theme,draft", [(390, "dark", False), (1366, "light", False), (390, "light", True)])
def test_scoped_card_preserves_edits_cancel_and_grant_selection(width, theme, draft):
    doc = render(
        draft=draft,
        task_overrides={
            "can_scan_folder": True,
            "can_edit_plan": True,
            "editor_draft": {"task_type": "documents"} if draft else {},
            "plan_values": {} if draft else {"task_type": "documents", "disk_limit": "19", "cron_expr": "@once"},
        },
    )
    progress = Progress(task_id=135, csrf="fixture-csrf", user_id=1, tenant_id=2)
    unexpected = []

    def serve(route):
        request = route.request
        url = urlsplit(request.url)
        if request.url.startswith(ORIGIN + "/web/browser-folders/"):
            return progress.route(route)
        if url.path == "/web/tasks/135" and request.method == "GET":
            return route.fulfill(content_type="text/html", body=doc)
        if url.path.startswith("/static/") and (ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / url.path[1:])
        if request.method == "POST" or url.query:
            unexpected.append(url.path)
        return route.abort()

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 830}, color_scheme=theme)
        page.set_default_timeout(4000)
        page.add_init_script(PICKER)
        page.route("**/*", serve)
        page.goto(ORIGIN + "/web/tasks/135?edit=1")
        title = page.locator("#task-edit-name")
        title.fill("Новое название")
        if not draft:
            page.locator('[data-task-resource-open="disk.list_folder"]').click()
        launcher = page.locator('[data-browser-task="135"]')
        before = page.evaluate("JSON.stringify([...new FormData(document.getElementById('task-edit'))])")
        launcher.click()
        dialog = page.locator("#browser-folder-dialog")
        expect(dialog).to_be_visible()
        page.evaluate(
            """async () => {
            await write('private.md', 'unique text');
            const grants = FolderDeviceGrants.forScope(1, 2);
            await grants.choose();
            window.showDirectoryPicker = () => {throw new DOMException('Cancel', 'AbortError');};
        }"""
        )
        dialog.locator("[data-bf=choose]").click()
        page.keyboard.press("Escape")
        expect(launcher).to_be_focused()
        assert progress.calls == []
        launcher.click()
        dialog.locator("[data-bf=granted]").click()
        page.locator("[data-fs-label]").click()
        page.locator("[data-fs-apply]").click()
        expect(dialog.locator("[data-bf=progress]")).to_contain_text("Индекс готов")
        query = dialog.locator("[data-bf=query]")
        assert query.evaluate("el => !el.form && !el.name")
        query.fill("unique")
        query.press("Enter")
        expect(dialog.locator("article")).to_have_count(1)
        expect(dialog.get_by_text("Вставить фрагмент в черновик")).to_have_count(0)
        assert dialog.locator("[data-browser-body]").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert page.evaluate("JSON.stringify([...new FormData(document.getElementById('task-edit'))])") == before
        expect(query).to_be_focused()
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(launcher).to_be_focused()
        expect(title).to_have_value("Новое название")
        assert len(page.context.pages) == 1 and progress.calls == ["start", "complete"] and not unexpected
        browser.close()


@pytest.mark.parametrize("hold", ["permission", "start"])
def test_offline_during_preparation_fences_late_authorization_and_lease(hold):
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        page.get_by_text("Open", exact=True).click()
        page.evaluate(
            """async boundary => {
            await write('delayed.txt', 'keep local');
            window.traversals = 0;
            const entries = FileSystemDirectoryHandle.prototype.entries;
            FileSystemDirectoryHandle.prototype.entries = function () {
                window.traversals++;
                return entries.call(this);
            };
            const delay = () => new Promise(resolve => { window.proceed = resolve; });
            if (boundary === 'permission') {
                const request = FileSystemHandle.prototype.requestPermission;
                FileSystemHandle.prototype.requestPermission = async function (permission) {
                    await delay();
                    return request.call(this, permission);
                };
            } else {
                const send = window.fetch;
                window.fetch = async (...args) => {
                    const response = await send(...args);
                    if (args[0] === '/web/browser-folders/start' && !window.proceed) await delay();
                    return response;
                };
            }
        }""",
            hold,
        )
        page.locator("[data-bf=choose]").click()
        page.wait_for_function("typeof window.proceed === 'function'")
        page.evaluate(
            """() => {
            window.dispatchEvent(new Event('offline'));
            window.dispatchEvent(new Event('online'));
            window.proceed();
        }"""
        )
        expect(page.locator("[data-bf=notice]")).to_contain_text("Нет связи")
        assert page.evaluate("[window.traversals, window.reads]") == [0, []]
        if hold == "permission":
            assert server.calls == [] and server.row is None
        else:
            assert server.calls == ["start", "pause"]
            assert server.row["state"] == "paused" and server.row["processed"] == 0
            page.locator("[data-bf=scan]").click()
            expect(page.locator("[data-bf=progress]")).to_contain_text("Индекс готов")
            assert server.starts == [server.row["folder_id"]] * 2
            assert page.evaluate("window.reads") == ["delayed.txt"]


def test_personal_cleanup_fences_restored_access_and_erases_only_the_local_orphan():
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        page.get_by_text("Open", exact=True).click()
        page.evaluate(
            """async () => {
            const root = await navigator.storage.getDirectory();
            const privateRoot = await root.getDirectoryHandle("private-folder", {create:true});
            const handle = await privateRoot.getFileHandle('private.txt', {create:true});
            const writer = await handle.createWritable();
            await writer.write("local document");
            await writer.close();
            window.showDirectoryPicker = async () => privateRoot;
        }"""
        )
        page.locator("[data-bf=choose]").click()
        expect(page.locator("[data-bf=progress]")).to_contain_text("Индекс готов")
        expect(page.locator("[data-bf=folder-name]")).to_have_text("private-folder")
        page.keyboard.press("Escape")
        folder_id = server.row["folder_id"]
        visible = [server.row]
        viewer = dict(server.viewer)
        requests = []

        def personal_status(route):
            requests.append(route.request.url)
            assert route.request.method == "GET" and route.request.url == ORIGIN + "/web/browser-folders/status"
            return route.fulfill(json={**viewer, "items": visible, "can_start": True})

        page.route("**/web/browser-folders/**", personal_status)
        page.evaluate(
            """() => {
            window.inspectIndex = async () => {
                const db = await FolderDeviceGrants.open("browser-folders:11:22");
                const count = store => new Promise(resolve => {
                    const request = db.transaction(store).objectStore(store).count();
                    request.onsuccess = () => resolve(request.result);
                });
                try { return await Promise.all([count("folders"),count("files")]); }
                finally { db.close(); }
            };
            BrowserFolders.open();
        }"""
        )
        expect(page.locator("[data-bf=choose]")).to_be_enabled()
        expect(page.locator("[data-bf=folders] button")).to_have_count(0)
        assert page.evaluate("window.inspectIndex()") == [1, 1]
        visible.clear()
        viewer["tenant_id"] += 1
        page.locator("[data-bf=reload]").click()
        expect(page.locator("[data-bf=notice]")).to_contain_text("изменился доступ")
        expect(page.locator("[data-bf=folders] button")).to_have_count(0)
        viewer.update(server.viewer)
        page.locator("[data-bf=reload]").click()
        expect(page.locator("[data-bf=folder-name]")).to_contain_text("Недоступная папка")
        expect(page.locator("[data-bf=scan]")).to_be_hidden()
        expect(page.locator("[data-bf=search]")).to_be_hidden()
        body = page.locator("[data-browser-body]").text_content()
        assert all(secret not in body for secret in ("private-folder", "private.txt", "local document", "Задача №7"))
        page.locator("[data-bf=remove]").click()
        # A late restoration must prevent the stale anonymous control from deleting an authorized record.
        visible.append(server.row)
        page.locator("[data-confirm-accept]").click()
        expect(page.locator("[data-bf=notice]")).to_contain_text("Запись папки изменилась")
        assert page.evaluate("window.inspectIndex()") == [1, 1]
        visible.clear()
        page.locator("[data-bf=reload]").click()
        page.locator("[data-bf=folders] button").click()
        page.locator("[data-bf=remove]").click()
        page.locator("[data-confirm-accept]").click()
        expect(page.locator("[data-bf=notice]")).to_contain_text("Папка удалена")
        assert page.evaluate("window.inspectIndex()") == [0, 0]
        assert requests and server.row["folder_id"] == folder_id
        assert server.calls == ["start", "complete"] and page.evaluate("window.reads") == ["private.txt"]


def test_settings_linked_scan_stops_on_revocation_and_does_not_inherit_restored_ref():
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        ref = page.evaluate(
            """async () => {
                await write("private.txt", "local content");
                const grant = await FolderDeviceGrants.forScope(11, 22).choose();
                window.FolderSelection = {open: async ({allowedRefs}) => {
                    if (!allowedRefs.includes(grant.ref)) throw Error('Grant not offered');
                    return [grant.ref];
                }};
                window.hold = "private.txt";
                window.permissionRequests = 0;
                const request = FileSystemHandle.prototype.requestPermission;
                FileSystemHandle.prototype.requestPermission = function(options) {
                    window.permissionRequests++;
                    return request.call(this, options);
                };
                return grant.ref;
            }"""
        )
        page.get_by_text("Open", exact=True).click()
        page.locator("[data-bf=granted]").click()
        expect(page.locator("html")).to_have_attribute("data-held", "true")
        assert page.evaluate("window.permissionRequests") == 0
        other = context.new_page()
        other.goto(PAGE)
        revoked = other.evaluate(
            """async ref => {
                const grants = FolderDeviceGrants.forScope(11, 22);
                await grants.list();
                return grants.revoke(ref);
            }""",
            ref,
        )
        expect(page.locator("[data-bf=progress]")).to_contain_text("Доступ к папке отозван")
        assert server.calls == ["start", "pause"] and server.row["processed"] == 0
        page.evaluate("window.release()")
        expect(page.locator("[data-bf=scan]")).to_be_hidden()
        expect(page.locator("[data-bf=search]")).to_be_hidden()
        assert (
            page.evaluate(
                """async () => {
                const db = await FolderDeviceGrants.open("browser-folders:11:22");
                try {
                    return await new Promise(resolve => {
                        const request = db.transaction("files").objectStore("files").count();
                        request.onsuccess = () => resolve(request.result);
                    });
                } finally { db.close(); }
            }"""
            )
            == 0
        )
        restored = other.evaluate(
            """async ref => {
                const grants = FolderDeviceGrants.forScope(11, 22);
                await grants.list();
                return grants.restore(ref);
            }""",
            revoked["ref"],
        )
        assert restored["ref"] not in (ref, revoked["ref"])
        other.close()
        page.keyboard.press("Escape")
        page.get_by_text("Open", exact=True).click()
        expect(page.locator("[data-bf=progress]")).to_contain_text("Доступ к папке отозван")
        expect(page.locator("[data-bf=scan]")).to_be_hidden()
        expect(page.locator("[data-bf=search]")).to_be_hidden()
        assert server.calls == ["start", "pause"]
        assert page.evaluate("window.permissionRequests") == 0


def test_revoking_settings_grant_hides_completed_index_and_existing_matches():
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        ref = page.evaluate(
            """async () => {
                await write("report.txt", "unique confidential fixture text");
                const grant = await FolderDeviceGrants.forScope(11, 22).choose();
                window.FolderSelection = {open: async () => [grant.ref]};
                return grant.ref;
            }"""
        )
        page.get_by_text("Open", exact=True).click()
        page.locator("[data-bf=granted]").click()
        expect(page.locator("[data-bf=progress]")).to_contain_text("Индекс готов")
        page.locator("[data-bf=query]").fill("unique confidential")
        page.locator("[data-bf=find]").click()
        expect(page.locator("[data-bf=results] article")).to_have_count(1)
        other = context.new_page()
        other.goto(PAGE)
        other.evaluate(
            """async ref => {
                const grants = FolderDeviceGrants.forScope(11, 22);
                await grants.list();
                await grants.revoke(ref);
            }""",
            ref,
        )
        expect(page.locator("[data-bf=results] article")).to_have_count(0)
        expect(page.locator("[data-bf=search]")).to_be_hidden()
        assert server.calls == ["start", "complete"]
        other.close()
        page.close()
        reopened = context.new_page()
        reopened.goto(PAGE + "?browser_folder=" + server.row["folder_id"])
        expect(reopened.locator("[data-bf=progress]")).to_contain_text("Доступ к папке отозван")
        expect(reopened.locator("[data-bf=search]")).to_be_hidden()
        expect(reopened.locator("[data-bf=scan]")).to_be_hidden()
        assert server.calls == ["start", "complete"]
