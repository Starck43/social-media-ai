"""Real task templates and tab handlers; external navigations and POSTs use synthetic responses only."""

import os
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from tests.unit_web.test_p22_t40_task_ux_and_today_connections import _templates
from tests.unit_web.test_p22_t41_task_edit_ux import _detail_ctx
from tests.unit_web.test_p22_t135_task_context import ROOT, render

__source_only__ = True
SITE = "https://task.test"
EDIT = '[data-hub-tab-pane="edit"]'
MANAGE = '[data-hub-tab-pane="manage"]'
FOLDER = '[data-folder-panel] button[data-browser-task="135"]'
QUERY = {"step": "collect", "queries": ["Выставка"]}


@pytest.mark.parametrize(
    "kind,editable,plan_right,run,readonly,expected",
    [
        ("documents", True, True, True, False, True),
        ("documents", False, True, True, False, False),
        ("documents", True, False, True, False, False),
        ("documents", True, True, False, False, False),
        ("documents", True, True, True, True, False),
        ("social", True, True, True, False, False),
        ("manual", True, True, True, False, False),
        (None, True, True, True, False, False),
    ],
)
def test_new_scan_is_next_to_scoped_folder_settings_only(kind, editable, plan_right, run, readonly, expected):
    plan = {"task_type": kind, "plan_readonly": readonly, "disk_limit": 5, "platforms": ["vk"]}
    doc = BeautifulSoup(
        render(
            editor=editable,
            task_overrides=dict(
                plan_values=plan,
                can_edit_plan=plan_right,
                can_scan_folder=run,
                sources=[{"name": "Каталог макетов", "source_type_label": "Папка диска"}] if expected else [],
            ),
        ),
        "html.parser",
    )
    assert not doc.select_one(f"{MANAGE} {FOLDER}")
    assert len(doc.select(FOLDER)) == int(expected)
    if expected:
        (summary,) = doc.select(f"{EDIT} [data-task-source-summary]")
        assert "Каталог макетов" in summary.get_text()
        assert summary.select_one('a[href*="step=documents"]') and not summary.select_one("a[href*='browser-folders']")
        assert doc.select_one(FOLDER)["type"] == "button"
    assert bool(doc.select_one('[data-browser-pauses="135"]')) == run


@pytest.mark.parametrize("editable", [False, True])
def test_deadline_uses_one_authorized_form_and_keeps_reopen(editable):
    ctx = _detail_ctx()
    ctx["task"].update(status="done", status_label="Завершено")
    ctx["actions"]["actions"] = [{"reference": "reopen"}] + ([{"reference": "edit"}] if editable else [])
    ctx["can_manage"] = editable
    doc = BeautifulSoup(_templates().get_template("web/task_hub_detail.html").render(**ctx), "html.parser")
    (date,) = doc.select('input[name="due_date"]')
    form = date.find_parent("form")
    assert form.find_parent(attrs={"data-hub-tab-pane": "edit"}) is not None
    assert urlsplit(form["action"]).path.endswith("/edit" if editable else "/deadline")
    assert form.select_one('[name="_csrf"]') and form.select_one('[name="expected_version"]')
    assert doc.select_one(f'{MANAGE} form[action*="/reopen/preview"]')


@pytest.mark.parametrize("editor,fields", [(False, []), (False, [QUERY]), (True, [QUERY])])
def test_role_query_editor_and_read_only_overview(editor, fields):
    doc = BeautifulSoup(
        render(
            editor=editor,
            task_overrides={
                "query_fields": fields,
                "plan_values": {"task_type": "social", "platforms": ["vk"], "plan_readonly": not editor},
                "trigger": {"enabled": True, "cron": "0 9 * * *", "revision": 3},
            },
        ),
        "html.parser",
    )
    assert not doc.select_one(f'{MANAGE} [name="queries"]')
    assert len(doc.select('[name="queries"]')) == int(bool(fields) or editor)
    if fields and not editor:
        (form,) = doc.select(f"{EDIT} #task-query-editor")
        assert form.find_parent("form") is None
        assert form.select_one('[name="step"]')["value"] == "collect"
        assert "приостановит расписание" in form.get_text()
    if not editor:
        assert not doc.select_one("#task-edit")
        assert doc.select_one('[data-hub-tab-btn="edit"]').get_text(strip=True) == "Обзор"


def test_title_only_creation_keeps_onboarding_without_scan():
    doc = BeautifulSoup(
        render(draft=True, task_overrides=dict(title="Новая задача", description="", can_scan_folder=True)),
        "html.parser",
    )
    assert doc.select_one(f"{EDIT} #task-edit-name") and doc.select_one(f"{EDIT} [data-setup-choice-block]")
    assert not doc.select_one(f"{EDIT}[hidden], {MANAGE}, {FOLDER}")


@pytest.mark.parametrize("width,theme,embedded", [(390, "dark", True), (1440, "light", False)])
def test_query_deep_link_opens_authorized_pane_and_preserves_draft(width, theme, embedded):
    params = {"tab": "manage", **({"embedded": "1"} if embedded else {})}
    markup = render(
        editor=False,
        embedded=embedded,
        query=params,
        task_overrides={
            "plan_values": {"task_type": "social", "plan_readonly": True},
            "query_fields": [QUERY, {"step": "collect_two", "queries": ["Анонсы"]}],
            "can_scan_folder": True,
        },
    )
    posts = []
    pauses = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc == "cdn.tailwindcss.com" and os.environ.get("T153_TAILWIND_JS"):
            return route.fulfill(path=os.environ["T153_TAILWIND_JS"], content_type="text/javascript")
        if url.netloc != "task.test":
            return route.abort()
        if route.request.method == "POST":
            posts.append((url.path, parse_qs(route.request.post_data or "")))
            return route.fulfill(content_type="text/html", body="<p>Сохранено</p>")
        if url.path == "/web/notifications":
            return route.fulfill(
                json=dict(
                    context=dict(user_id=1, workspace_id=2),
                    notifications=[],
                    count=0,
                    complete=True,
                    has_more=False,
                    task_events_authorized=False,
                    browser_pauses=pauses,
                )
            )
        if url.path.startswith("/static/") and (ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / url.path[1:])
        if url.path == "/web/tasks/135":
            return route.fulfill(content_type="text/html; charset=utf-8", body=markup)
        if url.path == "/fixture":
            return route.fulfill(
                content_type="text/html", body='<iframe style="border:0;width:100%;height:760px"></iframe>'
            )
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport=dict(width=width, height=820), color_scheme=theme)
        page.set_default_timeout(3500)
        page.add_init_script(f"localStorage.setItem('theme','{theme}')")
        page.context.route("**/*", serve)
        href = SITE + "/web/tasks/135?tab=manage" + ("&embedded=1" if embedded else "") + "#task-query-editor"
        if embedded:
            page.goto(SITE + "/fixture")
            page.locator("iframe").evaluate("(el, href) => el.src = href", href)
            card = page.frame_locator("iframe")
        else:
            page.goto(href)
            card = page
        tabs = card.get_by_role("tablist")
        field = card.locator("#task-query-editor textarea")
        expect(field).to_be_focused()
        expect(tabs.get_by_role("tab", name="Обзор")).to_have_attribute("aria-selected", "true")
        expect(card.locator(FOLDER)).to_have_count(0)
        assert card.locator(EDIT).evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        if os.environ.get("T153_TAILWIND_JS"):
            # The base shell uses the Tailwind preflight box model.
            assert card.locator("html").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        field.fill("Новые фразы")
        tabs.get_by_role("tab", name="Обзор").focus()
        page.keyboard.press("ArrowLeft")
        expect(tabs.get_by_role("tab", name="Управление")).to_be_focused()
        page.keyboard.press("ArrowRight")
        expect(field).to_have_value("Новые фразы")
        if embedded:
            page.evaluate(
                """() => document.querySelector("iframe").contentWindow.postMessage(
                {type:"task-editor-show-unsaved"}, location.origin)"""
            )
            confirm = card.get_by_role("dialog", name="Оставить изменения несохранёнными?")
            expect(confirm).to_be_visible()
            confirm.locator("[data-confirm-cancel]").click()
            expect(confirm).to_be_hidden()
            expect(field).to_have_value("Новые фразы")
        # A per-step POST must not silently discard a different unsaved step.
        other = card.locator('textarea[name="queries"]').nth(1)
        other.fill("Ещё один черновик")
        card.get_by_role("button", name="Сохранить запросы").first.click()
        confirm = card.get_by_role("dialog", name="Оставить изменения несохранёнными?")
        expect(confirm).to_be_visible()
        confirm.locator("[data-confirm-cancel]").click()
        expect(other).to_have_value("Ещё один черновик")
        other.fill("Анонсы")
        assert not posts
        if not embedded:
            banner = card.locator("[data-browser-pauses]")
            page.evaluate("async () => {window.bell = notificationsBell('test', 2, 1); await bell.load();}")
            expect(banner).to_be_hidden()
            pauses.append(
                dict(
                    task_id=135,
                    folder_id="bb432296-f17d-40d4-962b-99801fb77269",
                    incident_id="5de94196-6e71-4dd5-a4ea-8461ebb8f72b",
                    processed=8,
                )
            )
            page.evaluate("bell.load()")
            expect(banner.locator("button")).to_have_attribute("data-browser-folder", pauses[0]["folder_id"])
            expect(banner.locator("button")).to_have_attribute("data-browser-task", "135")
            expect(banner.locator("a")).to_have_count(0)
            expect(card.locator(FOLDER)).to_have_count(0)
        with page.expect_request_finished(lambda req: req.method == "POST"):
            card.get_by_role("button", name="Сохранить запросы").first.click()
        assert posts == [
            (
                "/web/tasks/135/queries",
                dict(_csrf=["fixture-csrf"], expected_version=["3"], step=["collect"], queries=["Новые фразы"]),
            )
        ]
        browser.close()


@pytest.mark.parametrize("initial", ["?edit=1#task-queries", "?tab=manage#task-query-editor"])
def test_owner_search_history_focuses_the_full_editor(initial):
    query, _ = initial[1:].split("#")
    doc = render(
        query=dict([query.split("=")]),
        task_overrides=dict(
            can_edit_plan=True, plan_values=dict(task_type="social", platforms=["vk"], queries="Выставка")
        ),
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport=dict(width=1280, height=860), reduced_motion="reduce")

        def serve(route):
            url = urlsplit(route.request.url)
            if url.netloc != "task.test":
                return route.abort()
            if url.path == "/web/tasks/135" and route.request.method == "GET":
                return route.fulfill(content_type="text/html; charset=utf-8", body=doc)
            asset = ROOT / "app" / url.path[1:]
            if url.path.startswith("/static/") and asset.is_file():
                return route.fulfill(path=asset)
            return route.abort()

        page.context.route("**/*", serve)
        page.goto(SITE + "/web/tasks/135" + initial)
        field = page.locator("#task-queries")
        expect(page.locator("[data-type-sidebar]")).to_be_visible()
        expect(field).to_be_focused()
        assert field.evaluate("el => el.form.id") == "task-edit"
        field.fill("Новая подборка")
        page.get_by_role("tab", name="Управление").click()
        page.get_by_role("tab", name="Редактировать").click()
        page.locator("[data-type-toggle]").first.click()
        expect(field).to_have_value("Новая подборка")
        expect(page.locator("#task-query-editor")).to_have_count(0)
        browser.close()


@pytest.mark.parametrize(
    "embedded,departure", [(False, "list"), (False, "decision"), (True, "decision"), (True, "close")]
)
def test_limited_draft_guards_real_departure(embedded, departure):
    markup = render(
        editor=False,
        contexts=True,
        embedded=embedded,
        query={"tab": "manage", **({"embedded": "1"} if embedded else {})},
        task_overrides={"plan_values": {"task_type": "social", "plan_readonly": True}, "query_fields": [QUERY]},
    )
    wrapper = render().replace(
        '<header class="shell-page-heading">',
        '<a href="/web/tasks/135?tab=manage#task-query-editor" data-unified-task-editor>Открыть карточку</a>'
        '<header class="shell-page-heading">',
        1,
    )
    visits, prompts = [], []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page()
        page.set_default_timeout(3500)

        def serve(route):
            req = route.request
            url = urlsplit(req.url)
            if url.netloc != "task.test":
                return route.abort()
            if url.path == "/fixture":
                return route.fulfill(content_type="text/html; charset=utf-8", body=wrapper)
            if url.path == "/web/tasks/135":
                return route.fulfill(content_type="text/html; charset=utf-8", body=markup)
            asset = ROOT / "app" / url.path[1:]
            if url.path.startswith("/static/") and asset.is_file():
                return route.fulfill(path=asset)
            if url.path in {"/web/tasks", "/web/tasks/135/decisions/preview"}:
                visits.append((req.method, url.path))
                return route.fulfill(content_type="text/html", body="<p>Destination</p>")
            return route.abort()

        page.context.route("**/*", serve)
        if embedded:
            page.goto(SITE + "/fixture")
            page.get_by_role("link", name="Открыть карточку").click()
            card = page.frame_locator("[data-unified-editor-dialog] > iframe")
        else:
            page.goto(SITE + "/web/tasks/135?tab=manage#task-query-editor")
            card = page
        field = card.locator("#task-query-editor textarea")
        field.fill("Изменено")
        link = card.get_by_role("link", name="К списку задач", exact=True)

        def respond(dialog):
            prompts.append(dialog.type)
            (dialog.dismiss if len(prompts) == 1 else dialog.accept)()

        page.on("dialog", respond)
        if departure == "close":
            close = page.locator('[data-unified-editor-dialog] header form[method="dialog"] button')
            close.click()
            confirm = card.get_by_role("dialog", name="Оставить изменения несохранёнными?")
            expect(confirm).to_be_visible()
            confirm.locator("[data-confirm-cancel]").click()
            expect(field).to_have_value("Изменено")
            close.click()
            confirm.locator("[data-confirm-accept]").click()
            expect(page.locator("[data-unified-editor-dialog]")).to_be_hidden()
            expect(page.locator("[data-unified-editor-dialog] > iframe")).not_to_have_attribute("src", re.compile(".+"))
            assert not prompts and not visits
            browser.close()
            return
        if departure == "list":
            with page.context.expect_page() as other:
                link.click(modifiers=["ControlOrMeta"])
            other.value.wait_for_load_state()
            expect(field).to_have_value("Изменено")
            assert not prompts
            visits.clear()
            click = link.click
            target = ("GET", "/web/tasks")
        else:
            card.get_by_role("tab", name="Управление").click()
            click = card.get_by_role("button", name="Принять…").click
            target = ("POST", "/web/tasks/135/decisions/preview")
        with page.expect_event("dialog"):
            click()
        assert prompts == ["beforeunload"] and not visits
        assert field.input_value() == "Изменено"
        click()
        if embedded:
            expect(card.get_by_text("Destination")).to_be_visible()
        else:
            page.wait_for_url(SITE + target[1])
        assert prompts == ["beforeunload", "beforeunload"] and visits == [target]
        browser.close()


@pytest.mark.parametrize("finish", ["discard", "save"])
def test_embedded_deadline_retry_is_unsaved_before_typing(finish):
    wrapper = render().replace(
        '<header class="shell-page-heading">',
        '<a href="/web/tasks/9?edit=1" data-unified-task-editor>Открыть карточку</a>'
        '<header class="shell-page-heading">',
        1,
    )
    ctx = _detail_ctx()
    ctx.update(embedded_editor=True, can_manage=False)
    ctx["request"].query_params = {"embedded": "1", "edit": "1"}
    ctx["task"].update(status="done", status_label="Завершено")
    ctx["actions"]["actions"] = [{"reference": "reopen"}]
    template = _templates().get_template("web/task_hub_detail.html")
    clean = template.render(**ctx)
    ctx["request"].query_params = {"embedded": "1"}
    draft = {"due_date": "2030-04-03", "due_time": "13:45"}
    rejected = template.render(**ctx, edit_step="timing", form_error="Сверьте срок.", form_values=draft)
    ctx["task"].update(due_input=draft["due_date"], due_time_input=draft["due_time"])
    saved = template.render(**ctx)
    posts, prompts = [], []

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != "task.test":
            return route.abort()
        if url.path == "/fixture":
            return route.fulfill(content_type="text/html; charset=utf-8", body=wrapper)
        if url.path == "/web/tasks/9":
            return route.fulfill(content_type="text/html; charset=utf-8", body=saved if posts else clean)
        if url.path == "/web/tasks/9/deadline" and req.method == "POST":
            posts.append(parse_qs(req.post_data))
            if len(posts) == 1:
                return route.fulfill(status=409, content_type="text/html; charset=utf-8", body=rejected)
            # Chromium bypasses interception on a 303 follow-up. Navigate within
            # the synthetic origin. The ASGI test verifies the actual 303 Location.
            return route.fulfill(
                content_type="text/html",
                body='<script>location.replace("/web/tasks/9?embedded=1&saved=1")</script>',
            )
        asset = ROOT / "app" / url.path[1:]
        if url.path.startswith("/static/") and asset.is_file():
            return route.fulfill(path=asset)
        return route.abort()

    def dismiss(dialog):
        prompts.append(dialog.type)
        dialog.dismiss()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page()
        page.set_default_timeout(3500)
        page.context.route("**/*", serve)
        page.on("dialog", dismiss)
        page.goto(SITE + "/fixture")
        page.get_by_role("link", name="Открыть карточку").click()
        host = page.locator("[data-unified-editor-dialog]")
        frame = host.locator(":scope > iframe")
        card = page.frame_locator("[data-unified-editor-dialog] > iframe")
        expect(frame).to_have_attribute("aria-busy", "false")
        for name, value in draft.items():
            card.locator(f'[name="{name}"]').fill(value)
        frame.evaluate("el => el.addEventListener('load', () => el.dataset.loaded = el.contentWindow.location.search)")
        submit = card.get_by_role("button", name="Сохранить срок")
        submit.click()
        expect(frame).to_have_attribute("data-loaded", "?embedded=1")
        expect(card.get_by_text("Сверьте срок.")).to_be_visible()
        close = host.locator('header form[method="dialog"] button')
        close.click()
        confirm = card.get_by_role("dialog", name="Оставить изменения несохранёнными?")
        expect(confirm).to_be_visible()
        confirm.locator("[data-confirm-cancel]").click()
        for name, value in draft.items():
            expect(card.locator(f'[name="{name}"]')).to_have_value(value)
        if finish == "discard":
            card.get_by_role("tab", name="Управление").click()
            with page.expect_event("dialog"):
                card.get_by_role("button", name="Вернуть в работу").click()
            assert prompts == ["beforeunload"]
            close.click()
            confirm.locator("[data-confirm-accept]").click()
            assert len(posts) == 1
        else:
            submit.click()
            expect(frame).to_have_attribute("data-loaded", "?embedded=1&saved=1")
            expect(card.locator('input[name="due_date"]')).to_have_value(draft["due_date"])
            expect(card.locator("[data-retry-draft]")).to_have_count(0)
            assert len(posts) == 2 and posts[1] == posts[0]
            close.click()
        expect(host).to_be_hidden()
        assert prompts == (["beforeunload"] if finish == "discard" else [])
        browser.close()
