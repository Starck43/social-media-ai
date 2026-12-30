"""Offline Chromium with actual scan, Scoped IndexedDB, and an OPFS system picker double."""

from playwright.sync_api import expect

from tests.shared.browser_folder_fixtures import PAGE, open_folder, workspace

__source_only__ = True


def test_resume_refresh_reuse_and_reviewed_draft():
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        open_folder(page)
        page.evaluate(
            """async () => {
            await write('first.md', '<img src=x> Только секрет ' + 'я'.repeat(600));
            await write('last.txt', 'ещё один секрет');
            await write('oversize.txt', 'x'.repeat(524289));
            await write('.private.txt', 'секрет');
            await write('photo.png', 'секрет');
        }"""
        )
        # Park the second read, independent of filesystem enumeration order.
        page.evaluate(
            """async () => {
            const dir = await navigator.storage.getDirectory();
            for await (const name of dir.keys()) {
                if (['first.md','last.txt'].includes(name)) window.hold = name;
            }
        }"""
        )
        expect(page.locator("[data-bf=choose]")).to_be_enabled()
        page.keyboard.press("Tab")
        expect(page.locator("[data-bf=choose]")).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.locator("html")).to_have_attribute("data-held", "true")
        held = page.evaluate("window.hold")
        page.locator("[data-bf=pause]").click()
        expect(page.locator("[data-bf=progress]")).to_contain_text("Приостановлено")
        assert server.row["processed"] == 1
        page.reload()
        open_folder(page)
        page.locator("[data-bf=scan]").click()
        expect(page.locator("[data-bf=progress]")).to_contain_text("Индекс готов")
        assert page.evaluate("window.reads") == [held]
        page.evaluate(
            """async () => {
            await write('new.txt', 'секрет');
            await (await navigator.storage.getDirectory()).removeEntry('last.txt');
        }"""
        )
        page.locator("[data-bf=scan]").click()
        expect(page.locator("[data-bf=notice]")).to_contain_text("Без изменений: 1")
        assert page.evaluate("window.reads") == [held, "new.txt"]
        page.locator("[data-bf=query]").fill("СЕКРЕТ")
        page.locator("[data-bf=query]").press("Enter")
        expect(page.locator("article")).to_have_count(2)
        assert page.locator("article h3").all_text_contents() == ["first.md", "new.txt"]
        expect(page.locator("article img")).to_have_count(0)
        assert page.evaluate("window.received") == []
        for width, theme in [(1200, "light"), (320, "dark")]:
            page.set_viewport_size({"width": width, "height": 740})
            page.emulate_media(color_scheme=theme)
            expect(page.locator("html.dark")).to_have_count(int(theme == "dark"))
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert page.locator("[data-browser-body]").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        text = page.locator("article p").first.text_content()
        assert len(text) == 480
        page.get_by_text("Вставить фрагмент в черновик").first.click()
        expect(page.locator("[data-bf=matches]")).to_contain_text("вставлен")
        assert page.evaluate("window.received") == [{"text": text, **server.viewer, "task_id": 7}]
        assert server.calls == ["start", "pause", "start", "complete", "start", "complete"]
        page.locator("[data-bf=remove]").click()
        page.keyboard.press("Escape")
        expect(page.locator("[data-bf=remove]")).to_be_focused()
        page.locator("[data-bf=remove]").click()
        page.locator("[data-confirm-accept]").click()
        expect(page.locator("[data-bf=notice]")).to_contain_text("Папка удалена")
        expect(page.locator("[data-bf=folder]")).to_be_hidden()
        assert server.calls[-1] == "remove"
        counts = page.evaluate(
            """async () => {
            const info = (await indexedDB.databases())[0];
            const db = await new Promise(resolve => {
                const req = indexedDB.open(info.name);
                req.onsuccess = () => resolve(req.result);
            });
            return Promise.all(Array.from(db.objectStoreNames, name => new Promise(resolve => {
                const req = db.transaction(name).objectStore(name).count();
                req.onsuccess = () => resolve(req.result);
            })));
        }"""
        )
        assert counts == [0, 0]


def test_lost_lease_permission_and_identity_isolation():
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        open_folder(page)
        page.evaluate("async () => { await write('test.txt', 'secret'); window.hold = 'test.txt'; }")
        page.locator("[data-bf=choose]").click()
        expect(page.locator("html")).to_have_attribute("data-held", "true")
        server.conflict = True
        page.evaluate("window.beat()")
        expect(page.locator("[data-bf=progress]")).to_contain_text("Приостановлено")
        assert server.calls == ["start", "heartbeat", "pause"]
        page.evaluate("window.release(); window.blocked = true;")
        page.locator("[data-bf=scan]").click()
        expect(page.locator("[data-bf=notice]")).to_contain_text("Разрешите чтение")
        assert server.calls[-2:] == ["start", "pause"]
        page.evaluate("window.blocked = false; window.hold = '';")
        page.locator("[data-bf=scan]").click()
        expect(page.locator("[data-bf=progress]")).to_contain_text("Индекс готов")
        assert page.evaluate("window.reads") == ["test.txt", "test.txt"]
        server.viewer["user_id"] += 1
        page.locator("[data-bf=query]").fill("secret")
        page.locator("[data-bf=query]").press("Enter")
        expect(page.locator("[data-bf=notice]")).to_contain_text("изменился доступ")
        expect(page.locator("article")).to_have_count(0)
        page.reload()
        open_folder(page)
        expect(page.locator("[data-bf=progress]")).to_contain_text("в том браузере")
        expect(page.locator("[data-bf=search]")).to_be_hidden()
        server.viewer["user_id"] -= 1
        server.row = None
        page.reload()
        open_folder(page)
        expect(page.locator("[data-bf=folder-name]")).to_contain_text("Недоступная папка")
        expect(page.locator("[data-bf=search]")).to_be_hidden()
        page.locator("[data-bf=remove]").click()
        page.locator("[data-confirm-accept]").click()
        expect(page.locator("[data-bf=notice]")).to_contain_text("Папка удалена")
        assert "remove" not in server.calls
        page.add_init_script(
            "Object.defineProperty(window, 'showDirectoryPicker', {value: undefined, writable: false})"
        )
        page.reload()
        open_folder(page)
        expect(page.locator("[data-bf=notice]")).to_contain_text("Chrome или Edge")
        expect(page.locator("[data-bf=choose]")).to_be_disabled()


def test_two_stale_pickers_share_one_run_and_removed_handle_cannot_resume():
    with workspace() as (context, server):
        first, other = context.new_page(), context.new_page()
        for page in (first, other):
            page.goto(PAGE)
            open_folder(page)
            expect(page.locator("[data-bf=choose]")).to_be_enabled()
            expect(page.locator("[data-bf=folders] button")).to_have_count(0)
        first.evaluate("async () => { await write('shared.md', 'text'); window.hold = 'shared.md'; }")
        first.locator("[data-bf=choose]").click()
        expect(first.locator("html")).to_have_attribute("data-held", "true")
        original = server.row["folder_id"]
        # The first tab still holds the file read, but not the identity reservation.
        other.locator("[data-bf=choose]").click()
        expect(other.locator("[data-bf=notice]")).to_contain_text("в другой вкладке")
        expect(other.locator("[data-bf=folders] button")).to_have_count(1)
        assert server.calls == ["start"] and server.row["folder_id"] == original
        assert other.evaluate("window.reads") == []
        first.evaluate("window.release()")
        expect(first.locator("[data-bf=progress]")).to_contain_text("Индекс готов")
        other.locator("[data-bf=reload]").click()
        expect(other.locator("[data-bf=scan]")).to_be_visible()
        first.locator("[data-bf=remove]").click()
        first.locator("[data-confirm-accept]").click()
        expect(first.locator("[data-bf=notice]")).to_contain_text("Папка удалена")
        other.locator("[data-bf=scan]").click()
        expect(other.locator("[data-bf=notice]")).to_contain_text("Запись папки изменилась")
        assert server.calls == ["start", "complete", "remove"] and server.row is None
        other.locator("[data-bf=choose]").click()
        expect(other.locator("[data-bf=notice]")).to_contain_text("Индекс готов")
        assert server.row["folder_id"] != original and other.evaluate("window.reads") == ["shared.md"]


def test_first_permission_denial_is_resumable_without_another_picker():
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        open_folder(page)
        page.evaluate("async () => { await write('retry.md', 'text'); window.blocked = true; }")
        page.locator("[data-bf=choose]").click()
        expect(page.locator("[data-bf=notice]")).to_contain_text("Разрешите чтение")
        assert server.calls == ["start", "pause"] and page.evaluate("window.reads") == []
        original = server.row["folder_id"]
        page.reload()
        open_folder(page)
        expect(page.locator("[data-bf=scan]")).to_have_text("Продолжить")
        page.locator("[data-bf=scan]").click()
        expect(page.locator("[data-bf=progress]")).to_contain_text("Индекс готов")
        assert server.calls == ["start", "pause", "start", "complete"]
        assert server.row["folder_id"] == original and page.evaluate("window.reads") == ["retry.md"]


def test_unconfirmed_start_reuses_first_uuid_even_when_status_lags():
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        open_folder(page)
        page.evaluate("write('retry.md', 'text')")
        server.lose_start = True
        page.locator("[data-bf=choose]").click()
        expect(page.locator("[data-bf=notice]")).to_contain_text("Нет связи")
        (original,) = server.starts
        assert server.row is None and page.evaluate("window.reads") == []
        page.reload()
        open_folder(page)
        expect(page.locator("[data-bf=progress]")).to_contain_text("Запуск не подтверждён")
        expect(page.locator("[data-bf=folder-name]")).to_contain_text("Недоступная папка")
        expect(page.locator("[data-bf=search]")).to_be_hidden()
        expect(page.locator("[data-bf=scan]")).to_be_hidden()
        expect(page.locator("[data-bf=remove]")).to_be_hidden()
        # A stale control must not bypass the lock-time check of the unresolved reservation.
        page.locator("[data-bf=remove]").evaluate("el => el.click()")
        page.locator("[data-confirm-accept]").click()
        expect(page.locator("[data-bf=notice]")).to_contain_text("Запись папки изменилась")
        expect(page.locator("[data-bf=remove]")).to_be_hidden()
        server.lose_start = False
        page.locator("[data-bf=choose]").click()
        expect(page.locator("[data-bf=notice]")).to_contain_text("Индекс готов")
        assert server.starts == [original, original]
        expect(page.locator("[data-bf=folders] button")).to_have_count(1)


def test_late_status_settles_pending_identity_before_remote_removal():
    with workspace() as (context, server):
        page = context.new_page()
        page.goto(PAGE)
        open_folder(page)
        server.lose_start = True
        page.locator("[data-bf=choose]").click()
        expect(page.locator("[data-bf=notice]")).to_contain_text("Нет связи")
        (original,) = server.starts
        server.row = dict(folder_id=original, state="paused", task_id=7, processed=0)
        page.locator("[data-bf=reload]").click()
        expect(page.locator("[data-bf=scan]")).to_be_visible()
        expect(page.locator("[data-bf=remove]")).to_be_visible()
        server.row = None
        server.lose_start = False
        page.locator("[data-bf=scan]").click()
        expect(page.locator("[data-bf=notice]")).to_contain_text("Запись папки изменилась")
        assert server.starts == [original]
        page.locator("[data-bf=choose]").click()
        expect(page.locator("[data-bf=notice]")).to_contain_text("Индекс готов")
        assert len(server.starts) == 2 and server.starts[1] != original
