"""Actual shared folder dialog in offline Chromium; provider transport and OS picker are simulated."""

import json
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, environment

__source_only__ = True

ORIGIN = "https://folder-dialog.test"
CLOUD = "/web/knowledge/folders/22/selections"
DEVICE = "/web/browser-folders/selection-context"
IDENTITY = {"user_id": 10, "tenant_id": 20}
LOCAL_A = "386890c3-c2e6-4503-9019-de1c4a1f66bc"
LOCAL_B = "386890c3-c2e6-4503-9019-de1c4a1f66be"
LOCAL_STALE = "386890c3-c2e6-4503-9019-de1c4a1f66bf"
CLOUD_A = "yandex-folder:" + "1" * 64
CLOUD_B = "yandex-folder:" + "2" * 64
ROOT_REF = "yandex-folder:" + "0" * 64
LIST_ONLY = "yandex-folder:" + "3" * 64

SCOPE = "1" * 32
CSRF = "2" * 64
REVISION = "3" * 64


def cloud_row(label, ref, *, read=True, listing=True):
    return {
        "label": label,
        "ref": ref,
        "choice": ref[-1] * 43,
        "navigation_allowed": True,
        "list_allowed": listing,
        "read_allowed": read,
    }


ROOT_ROW = cloud_row("Корень", ROOT_REF)
NESTED_ROW = cloud_row("Архив", CLOUD_A)
SUBDIRECTORY_ROW = cloud_row("Договоры", CLOUD_B)
LIST_ONLY_ROW = cloud_row("Только список", LIST_ONLY, read=False)

DEVICE_FIXTURE = """
window.localValidation = [];
window.FolderDeviceGrants = {
    supported: () => true,
    forScope(user, workspace, verify) {
        if (String(user) !== '10' || String(workspace) !== '20') throw Error('Wrong browser scope');
        const rows = window.localRows;
        async function validateMany(refs) {
            window.localValidation.push(refs);
            if (!(await verify()) || refs.some(ref => !rows.some(row => row.ref === ref && row.status === 'ready'))) {
                throw new DOMException('Out of scope', 'NotAllowedError');
            }
            return refs.map(ref => rows.find(row => row.ref === ref));
        }
        return {
            supported: () => true,
            list: async () => rows,
            choose: async () => {
                if (!(await verify())) throw new Error('Unavailable');
                if (window.capacityFilled) throw new DOMException('Storage cap', 'QuotaExceededError');
                rows.push({ref: crypto.randomUUID(), label: 'Новая папка', status:'ready'});
            },
            forget: async ref => {
                const i = rows.findIndex(x => x.ref === ref && x.status === 'revoked');
                if (i < 0 || !(await verify())) throw new Error('Unavailable');
                rows.splice(i, 1);
                window.capacityFilled = false;
            },
            revoke: async ref => {
                const row=rows.find(x => x.ref === ref);
                if (!row || !(await verify())) throw new Error('Unavailable');
                Object.assign(row, {ref: crypto.randomUUID(), status: 'revoked'});
            },
            validateMany,
            validate: async ref => (await validateMany([ref]))[0],
        };
    },
};
"""


class DialogTransport:
    def __init__(self):
        self.calls = []
        self.in_scope = True
        self.fail_return = False
        self.revoked = False
        self.revision = REVISION
        self.markup = environment().get_template("web/_folder_selection_dialog.html").render()
        self.markup += environment().get_template("web/_confirm.html").render()

    def view(self):
        return {
            **IDENTITY,
            "scope": SCOPE,
            "csrf": CSRF,
            "revision": self.revision,
            "root_label": ROOT_ROW["label"],
            "root_list_allowed": True,
            "restrictions": [{"label": NESTED_ROW["label"], "choice": "8" * 43}] if self.revoked else [],
        }

    def route(self, route):
        request = route.request
        url = urlsplit(request.url)
        assert not url.query
        if url.path == "/":
            theme = "background:#141821;color:#f8f9fa;" if self.width == 390 else ""
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f"""
                <!doctype html><html lang="ru"><meta name="viewport" content="width=device-width,initial-scale=1">
                <link rel="stylesheet" href="/static/css/folder-selection.css">
                <style>
                    html {{ --color-text: #121212; --color-surface: #fafafa; --color-border: #777;
                        --color-accent: #1752a5; }}
                    body {{ {theme} }}
                    .sr-only {{ position:absolute; width:1px; height:1px; opacity:0; }}
                    svg {{ width:1em; height:1em; }} ul {{padding:0;}}
                </style>
                <main data-connectors data-connector-user="10" data-connector-workspace="20">
                   <button type="button" data-folder-open id="open">Open test caller</button>
                   <label>Draft <input id="draft" value="preserve me"></label>
                {self.markup}</main></html>
                """,
            )
            return
        if url.path == "/static/css/folder-selection.css":
            route.fulfill(path=ROOT / "app/static/css/folder-selection.css")
            return
        if url.path == DEVICE:
            assert request.method == "GET" and request.post_data is None
            self.calls.append(("device",))
            route.fulfill(json=IDENTITY if self.in_scope else {**IDENTITY, "tenant_id": 21})
            return
        assert url.path == CLOUD, (request.method, request.url)
        if request.method == "GET":
            assert request.post_data is None
            self.calls.append(("open",))
            route.fulfill(json=self.view())
            return

        assert request.method == "POST"
        assert request.headers["content-type"].startswith("application/x-www-form-urlencoded")
        form = {key: entries[0] for key, entries in parse_qs(request.post_data, keep_blank_values=True).items()}
        assert set(form) == {"_csrf", "scope", "action", "choice", "choices", "offset", "access"}
        assert form["_csrf"] == CSRF and form["scope"] == SCOPE
        assert form["access"] == "read" and form["offset"] == "0"
        if form["action"] == "list":
            assert form["choices"] == "[]"
            if form["choice"] in ("", ROOT_ROW["choice"]):
                nested = {**NESTED_ROW, "choice": "9" * 43} if self.revision != REVISION else NESTED_ROW
                current, parent, items = ROOT_ROW, None, [LIST_ONLY_ROW] if self.revoked else [nested, LIST_ONLY_ROW]
            else:
                assert form["choice"] == NESTED_ROW["choice"]
                current, parent, items = (
                    NESTED_ROW,
                    {"label": ROOT_ROW["label"], "choice": ROOT_ROW["choice"]},
                    [SUBDIRECTORY_ROW],
                )
            self.calls.append(("list", current["ref"]))
            route.fulfill(
                json={
                    "revision": self.revision,
                    "current": current,
                    "parent": parent,
                    "items": items,
                    "next_offset": None,
                }
            )
            return
        if form["action"] in {"revoke", "restore"}:
            assert form["choices"] == "[]"
            restore = form["action"] == "restore"
            assert form["choice"] == ("8" * 43 if restore else NESTED_ROW["choice"])
            assert restore is self.revoked
            self.revoked = not restore
            self.revision = ("5" if restore else "4") * 64
            self.calls.append((form["action"], form["choice"]))
            route.fulfill(json=self.view())
            return
        assert form["action"] == "return" and form["choice"] == ""
        tokens = json.loads(form["choices"])
        assert tokens == [NESTED_ROW["choice"], SUBDIRECTORY_ROW["choice"]]
        self.calls.append(("return", tokens))
        if self.fail_return:
            route.fulfill(status=409)
        else:
            route.fulfill(json={"refs": [CLOUD_A, CLOUD_B]})


@contextmanager
def dialog_page(width, *, provider, allowed_refs=None):
    viewport = {"width": width, "height": 844}
    transport = DialogTransport()
    transport.width = width
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport=viewport)
        context.route("**/*", transport.route)
        page = context.new_page()
        page.goto(ORIGIN)
        page.evaluate(
            "(rows) => { window.localRows = rows; }",
            [
                {"ref": LOCAL_A, "label": "Проекты", "status": "ready"},
                {"ref": LOCAL_B, "label": "Договоры", "status": "ready"},
                {"ref": LOCAL_STALE, "label": "Старая папка", "status": "stale"},
            ],
        )
        page.add_script_tag(content=DEVICE_FIXTURE)
        page.add_script_tag(path=ROOT / "app/static/js/ui-confirm.js")
        page.add_script_tag(path=ROOT / "app/static/js/folder-selection.js")
        args = {"provider": provider, "connectionId": 22, "access": "read"}
        if allowed_refs is not None:
            args["allowedRefs"] = allowed_refs
        page.evaluate(
            """options => {
                const launcher = document.getElementById('open');
                launcher.onclick = () => {
                    window.result = 'pending';
                    FolderSelection.open({launcher, ...options}).then(value => window.result = value);
                };
            }""",
            args,
        )
        yield page, transport
        browser.close()


def get_row(page, label):
    return page.locator("[data-fs-list] li").filter(has_text=label)


def click_option(page, label):
    get_row(page, label).locator("label").click()


@pytest.mark.parametrize("width", [390, 1440])
def test_device_dialog_returns_only_explicit_ready_refs_and_restores_focus(width):
    with dialog_page(width, provider="device") as (page, transport):
        launcher = page.locator("#open")
        launcher.click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_be_visible()
        expect(get_row(page, "Старая папка").locator("[data-fs-check]")).to_be_disabled()
        rect = dialog.bounding_box()
        assert rect["x"] >= 0 and rect["x"] + rect["width"] <= width and rect["width"] <= 544
        click_option(page, "Проекты")
        click_option(page, "Договоры")
        expect(dialog.locator("[data-fs-count]")).to_contain_text("2")
        assert page.evaluate("window.result") == "pending"
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(launcher).to_be_focused()
        assert page.evaluate("window.result") is None
        assert page.evaluate("window.localValidation") == []

        launcher.click()
        expect(dialog.locator("[data-fs-apply]")).to_be_disabled()
        click_option(page, "Проекты")
        click_option(page, "Договоры")
        dialog.locator("[data-fs-apply]").click()
        expect(dialog).to_be_hidden()
        expect(launcher).to_be_focused()
        assert page.evaluate("window.result") == [LOCAL_A, LOCAL_B]
        assert page.evaluate("window.localValidation") == [[LOCAL_A, LOCAL_B]]
        expect(page.get_by_label("Draft")).to_have_value("preserve me")
        assert transport.calls and all(call == ("device",) for call in transport.calls)


def test_narrowed_caller_rejects_forged_row_and_changed_device_scope_without_replacing_draft():
    with dialog_page(390, provider="device", allowed_refs=[LOCAL_A]) as (page, transport):
        page.locator("#open").click()
        dialog = page.get_by_role("dialog")
        expect(get_row(page, "Проекты")).to_be_visible()
        foreign = get_row(page, "Договоры").locator("[data-fs-check]")
        if foreign.count():
            expect(foreign).to_be_disabled()
            foreign.evaluate("el => { el.disabled = false; el.click(); }")
        expect(dialog.locator("[data-fs-apply]")).to_be_disabled()
        assert page.evaluate("window.localValidation") == []

        click_option(page, "Проекты")
        transport.in_scope = False
        dialog.locator("[data-fs-apply]").click()
        expect(dialog.locator("[data-fs-notice]")).not_to_be_empty()
        assert page.evaluate("window.result") == "pending"
        expect(page.get_by_label("Draft")).to_have_value("preserve me")
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        assert page.evaluate("window.result") is None


@pytest.mark.parametrize("stale", [False, True])
def test_cloud_dialog_confirms_two_nested_folders_or_refuses_stale_policy(stale):
    with dialog_page(1440, provider="yandex_disk") as (page, transport):
        page.locator("#open").click()
        dialog = page.get_by_role("dialog")
        expect(get_row(page, "Только список").locator("[data-fs-check]")).to_be_disabled()
        click_option(page, "Архив")
        get_row(page, "Архив").get_by_role("button").first.click()
        click_option(page, "Договоры")
        expect(dialog.locator("[data-fs-count]")).to_contain_text("2")
        assert transport.calls == [("open",), ("list", ROOT_REF), ("list", CLOUD_A)]
        transport.fail_return = stale
        dialog.locator("[data-fs-apply]").click()
        if stale:
            expect(dialog.locator("[data-fs-notice]")).to_contain_text("Не удалось подтвердить доступ")
            assert page.evaluate("window.result") == "pending"
            page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        assert page.evaluate("window.result") == (None if stale else [CLOUD_A, CLOUD_B])
        expect(page.get_by_label("Draft")).to_have_value("preserve me")
        assert transport.calls[-1] == ("return", [NESTED_ROW["choice"], SUBDIRECTORY_ROW["choice"]])


def test_narrowed_cloud_caller_cannot_fall_back_to_settings_endpoints():
    with dialog_page(390, provider="yandex_disk", allowed_refs=[CLOUD_A]) as (page, transport):
        page.locator("#open").click()
        expect(page.get_by_role("dialog")).not_to_be_visible()
        assert page.evaluate("window.result") is None
        assert transport.calls == []
        expect(page.get_by_label("Draft")).to_have_value("preserve me")


def test_cloud_revoke_restore_does_not_select_the_restored_folder_or_change_sibling():
    with dialog_page(1440, provider="yandex_disk") as (page, transport):
        page.locator("#open").click()
        dialog = page.get_by_role("dialog")
        click_option(page, "Архив")
        expect(dialog.locator("[data-fs-count]")).to_contain_text("1")
        dialog.get_by_text("Управление доступом", exact=True).click()
        revoke = get_row(page, "Архив").get_by_role("button", name="Отозвать")
        revoke.focus()
        page.keyboard.press("Enter")
        page.locator("[data-confirm-accept]").click()
        expect(get_row(page, "Архив")).to_have_count(0)
        expect(dialog.locator("[data-fs-manage]")).to_be_focused()
        expect(get_row(page, "Только список").locator("[data-fs-check]")).to_be_disabled()
        expect(dialog.locator("[data-fs-apply]")).to_be_disabled()
        expect(dialog.locator("[data-fs-restrictions]")).to_contain_text("Архив")
        restore = dialog.get_by_role("button", name="Снять ограничение")
        restore.focus()
        page.keyboard.press("Enter")
        expect(dialog.locator("[data-fs-manage]")).to_be_focused()
        restored = get_row(page, "Архив").locator("[data-fs-check]")
        expect(restored).to_be_enabled()
        expect(restored).not_to_be_checked()
        expect(get_row(page, "Только список").locator("[data-fs-check]")).to_be_disabled()
        expect(dialog.locator("[data-fs-apply]")).to_be_disabled()
        assert transport.calls == [
            ("open",),
            ("list", ROOT_REF),
            ("revoke", NESTED_ROW["choice"]),
            ("list", ROOT_REF),
            ("restore", "8" * 43),
            ("list", ROOT_REF),
        ]
        assert page.evaluate("window.result") == "pending"
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(page.get_by_label("Draft")).to_have_value("preserve me")


def test_device_revoke_explains_separate_manual_and_browser_access():
    with dialog_page(390, provider="device") as (page, transport):
        page.locator("#open").click()
        dialog = page.get_by_role("dialog")
        expect(get_row(page, "Проекты")).to_be_visible()
        hint = dialog.locator("[data-fs-device-note]")
        expect(hint).to_be_hidden()
        dialog.get_by_text("Управление доступом", exact=True).click()
        expect(hint).to_contain_text("ручной поиск сохранит свой доступ")
        expect(hint).to_contain_text("настройки сайта в браузере")
        get_row(page, "Проекты").get_by_role("button", name="Убрать из разрешённых").click()
        page.locator("[data-confirm-accept]").click()
        expect(get_row(page, "Проекты").locator("[data-fs-status]")).to_have_text("Не разрешена в «Моих подключениях»")
        expect(get_row(page, "Договоры").locator("[data-fs-check]")).to_be_enabled()
        assert all(call == ("device",) for call in transport.calls)


def test_keyboard_navigation_focus_follows_nested_folder_and_back():
    with dialog_page(390, provider="yandex_disk") as (page, _):
        page.locator("#open").click()
        dialog = page.get_by_role("dialog")
        get_row(page, "Архив").get_by_role("button", name="Открыть").focus()
        page.keyboard.press("Enter")
        heading = dialog.locator("[data-fs-current]")
        expect(heading).to_have_text("Архив")
        expect(heading).to_be_focused()
        dialog.locator("[data-fs-up]").focus()
        page.keyboard.press("Enter")
        expect(heading).to_have_text("Корень")
        expect(heading).to_be_focused()


@pytest.mark.parametrize("nested", [False, True])
def test_scoped_cloud_read_without_list_and_navigation_only_ancestor(nested):
    with dialog_page(390, provider="yandex_disk") as (page, transport):
        current = cloud_row("Корень", ROOT_REF, read=False, listing=False)
        folder = cloud_row("Архив", CLOUD_A, read=not nested, listing=False)
        leaf = cloud_row("Договоры", CLOUD_B, listing=False)
        expected = leaf if nested else folder
        page.evaluate(
            """({view, current, folder, leaf, expected, staleSibling})=>{
                const launcher=document.getElementById('open');
                window.calls=[];
                launcher.onclick=()=>{
                    window.result='pending';
                    const cloudCaller={
                        open:async()=>view,
                        act:async({action, choice, choices, access})=>{
                            window.calls.push({action, choice, choices, access});
                            if(action==='list'){
                                if(choice==='') return {revision:view.revision,current,items:[folder, staleSibling]};
                                if(choice===folder.choice) return {revision:view.revision,current:folder,items:[leaf]};
                            }
                            if(action==='return' && access==='read' && choices.length===1 &&
                                choices[0]===expected.choice) return {refs:[expected.ref]};
                            throw new Error('Outside the trusted caller scope');
                        }
                    };
                    FolderSelection.open({launcher,provider:'yandex_disk',connectionId:'22',cloudCaller,
                        allowedRefs:[current.ref,folder.ref,expected.ref]}).then(value=>{window.result=value;});
                };
            }""",
            {
                "view": transport.view(),
                "current": current,
                "folder": folder,
                "leaf": leaf,
                "expected": expected,
                "staleSibling": cloud_row("Другая папка", LIST_ONLY),
            },
        )
        page.locator("#open").click()
        dialog = page.get_by_role("dialog")
        expect(get_row(page, "Корень").locator("[data-fs-check]")).to_be_disabled()
        sibling = get_row(page, "Другая папка").locator("[data-fs-check]")
        expect(sibling).to_be_disabled()
        expect(dialog.locator("[data-fs-apply]")).to_be_disabled()
        archive = get_row(page, "Архив").locator("[data-fs-check]")
        if nested:
            expect(archive).to_be_disabled()
            get_row(page, "Архив").get_by_role("button", name="Открыть").click()
            expect(dialog.locator("[data-fs-current]")).to_have_text("Архив")
            expect(get_row(page, "Архив").locator("[data-fs-check]")).to_be_disabled()
        else:
            expect(archive).to_be_enabled()
        click_option(page, expected["label"])
        dialog.locator("[data-fs-apply]").click()
        expect(dialog).to_be_hidden()
        assert page.evaluate("window.result") == [expected["ref"]]
        assert page.evaluate("window.calls")[-1] == {
            "action": "return",
            "choice": "",
            "choices": [expected["choice"]],
            "access": "read",
        }
        assert transport.calls == []
        expect(page.get_by_label("Draft")).to_have_value("preserve me")


def test_device_dialog_can_reclaim_revoked_capacity_without_reopening():
    with dialog_page(390, provider="device") as (page, transport):
        page.evaluate("window.capacityFilled = true")
        page.locator("#open").click()
        dialog = page.get_by_role("dialog")
        dialog.locator("[data-fs-add]").click()
        expect(dialog.locator("[data-fs-notice]")).to_contain_text("Сохранено 32 папки")
        expect(dialog.locator("[data-fs-manage]")).to_be_checked()
        expect(get_row(page, "Проекты").get_by_role("button", name="Забыть папку")).to_have_count(0)
        get_row(page, "Проекты").get_by_role("button", name="Убрать из разрешённых").click()
        page.locator("[data-confirm-accept]").click()
        get_row(page, "Проекты").get_by_role("button", name="Забыть папку").click()
        page.locator("[data-confirm-accept]").click()
        expect(get_row(page, "Проекты")).to_have_count(0)
        expect(get_row(page, "Договоры").locator("[data-fs-check]")).to_be_enabled()
        dialog.locator("[data-fs-add]").click()
        expect(get_row(page, "Новая папка")).to_be_visible()
        expect(dialog.locator("[data-fs-count]")).to_have_text("Выбрано: 0")
        expect(dialog.locator("[data-fs-apply]")).to_be_disabled()
        assert all(call == ("device",) for call in transport.calls)
