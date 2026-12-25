"""First-use hint through the shared chat GET and the task card's actual iframe."""

import asyncio
import json
from os import environ
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import APIRouter
from playwright.sync_api import expect, sync_playwright

from tests.source_import_isolation import load_isolated_source
from tests.unit_web.test_p20_t08_chat_workspace import _build_jinja_env, _chat_page_context
from tests.unit_web.test_p22_t135_task_context import render as render_task

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]
BANNER = "[data-task-chat-intro]"
EMPTY, SECOND, EXISTING, HIDDEN, DENIED, FAILED, BOUND, TURN = range(135, 143)


class DeniedConversation(Exception):
    reason = "conversation_unavailable"


def chat_page(task_id, *, embedded=True, user_id=1, tenant_id=1, ajax=False):
    """Use the real GET handler and templates; replace only DB-backed readers."""
    template = _build_jinja_env()
    context = _chat_page_context(
        request=NS(query_params={"embedded": "1"} if embedded else {}),
    )
    context["user"].id = user_id
    context["tenant"].id = tenant_id

    def render(_request, name, **extra):
        return template.get_template(name).render(**{**context, **extra})

    async def get_scope(selected):
        if selected == DENIED:
            raise DeniedConversation
        return NS(
            is_task=selected is not None,
            task_id=selected,
            title="Задача" if selected is not None else "Основной чат",
            kind="task" if selected is not None else "main",
            session_id=None if selected in (EMPTY, SECOND, TURN) else selected,
            scenario_name="",
            step="",
            delegation=True,
            reason="",
        )

    async def get_transcript(session):
        if session == FAILED:
            raise RuntimeError("history read failed")
        if session == HIDDEN:
            return [NS(role="tool", content="Скрытая техническая запись")]
        if session == EXISTING:
            return [
                NS(id=i, role="user", content=f"Синтетическое сообщение {i}", created_at=None) for i in range(1, 40)
            ]
        return []

    async def policy(**_kwargs):
        return NS(to_public_dict=dict)

    async def connector_search(_user):
        return {"enabled": False, "devices": []}

    async def false_lookup(*_a, **_kw):
        return False

    async def empty_catalog(*_a, **_kw):
        return []

    async def empty_tabs(*_a, **_kw):
        return {}

    module = load_isolated_source(
        "t151_chat_get",
        ROOT / "app/web/chat.py",
        imports={
            "app.agent.context": NS(strip_task_topic=lambda text: text),
            "app.agent.quick_replies": NS(split_quick_replies=lambda text: (text, [])),
            "app.services.task_chat": NS(
                ChatScope=NS,
                TaskChatDenied=DeniedConversation,
                task_chat_actor_id=lambda *_: None,
                task_chat_service=NS(conversation=get_scope),
            ),
            "app.services.ai.personal_catalog": NS(chat_model_options=empty_catalog),
            "app.services.chat_attachments": NS(resolve_workspace_attachment_policy=policy),
            "app.services.task_editor_drafts": NS(MARKER="[task-editor-draft-v1]\n", draft_payload=None),
            "app.web.chat_workspace": NS(router=APIRouter(), retired_task_selection=None),
            "app.web.deps": NS(add_flash=None, ensure_csrf=None, render=render, render_section_denied=None),
            "app.web.nav": NS(section_of=lambda _url: "chat"),
        },
    )
    module._transcript = get_transcript
    module._company_connector_search_options = connector_search
    module._confirmation_pending = false_lookup
    module._tabs = empty_tabs
    request = NS(
        session={},
        headers={"accept": "application/json"} if ajax else {},
        state=NS(web_user=context["user"], tenant_id=tenant_id, memberships=[], web_perms=context["perms"]),
    )
    return asyncio.run(module.chat_page(request, conversation=f"task:{task_id}" if task_id else None))


def test_only_verified_empty_raw_task_transcript_offers_hint():
    assert "data-task-chat-intro x-ref=" in chat_page(EMPTY)
    for case in (EXISTING, HIDDEN, BOUND, DENIED, None):
        assert "data-task-chat-intro" not in chat_page(case)
    assert "data-task-chat-intro" not in chat_page(EMPTY, embedded=False)
    with pytest.raises(RuntimeError, match="history read failed"):
        chat_page(FAILED)
    assert "task-drawer-agent-banner" not in render_task(draft=True)
    assert "data-assist-handoff-prompt" in render_task(draft=True)
    assert json.loads(chat_page(EMPTY, ajax=True).body)["task_chat_started"] is False
    hidden = json.loads(chat_page(HIDDEN, ajax=True).body)
    assert hidden["messages"] == [] and hidden["task_chat_started"] is True
    bound = json.loads(chat_page(BOUND, ajax=True).body)
    assert bound["messages"] == [] and bound["task_chat_started"] is True


@pytest.mark.parametrize(("width", "theme"), [(375, "dark"), (1440, "light")])
def test_task_card_opens_chat_and_remembers_dismissal_without_sending(width, theme):
    alpine = Path(environ.get("T151_ALPINE_JS", "/nonexistent/alpine.js"))
    if not alpine.is_file():
        pytest.skip("Set T151_ALPINE_JS to Alpine 3.14.1 as pinned in base.html")
    chats = {i: chat_page(i) for i in (EMPTY, SECOND, EXISTING, BOUND, DENIED, TURN, None)}
    other_user = chat_page(EMPTY, user_id=2)
    other_tenant = chat_page(EMPTY, tenant_id=2)
    wrappers = {
        i: render_task(draft=True).replace(f"task:{EMPTY}", f"task:{i}")
        for i in (EMPTY, SECOND, EXISTING, FAILED, BOUND, DENIED, TURN)
    }
    turn_requests = []
    non_get = []
    errors = []

    def serve(route):
        url = urlsplit(route.request.url)
        if route.request.method == "POST" and url.netloc == "task.test" and url.path == "/web/chat":
            form = parse_qs(route.request.post_data or "")
            if form.get("conversation") == [f"task:{TURN}"]:
                turn_requests.append(form["text"])
                if len(turn_requests) == 1:
                    route.fulfill(status=503, json={"error": "Синтетический отказ"})
                else:
                    # /stop creates the binding and can return an empty successful transcript.
                    route.fulfill(json={"messages": [], "task_chat_started": True})
                return
        if route.request.method != "GET":
            non_get.append((route.request.method, url.path))
            route.abort()
        elif "alpinejs@" in url.path:
            route.fulfill(path=alpine, content_type="application/javascript")
        elif url.netloc != "task.test":
            route.fulfill(
                content_type="application/javascript",
                body="window.tailwind={};window.marked={setOptions(){},parse:s=>s};",
            )
        elif url.path.startswith("/static/"):
            asset = ROOT / "app" / url.path.lstrip("/")
            route.fulfill(path=asset) if asset.is_file() else route.fulfill(status=404)
        elif url.path.startswith("/web/tasks/"):
            route.fulfill(content_type="text/html; charset=utf-8", body=wrappers[int(url.path.split("/")[3])])
        elif url.path == "/web/chat":
            query = parse_qs(url.query)
            selection = query.get("conversation", ["main"])[0]
            task_id = int(selection.split(":")[1]) if selection.startswith("task:") else None
            if task_id == FAILED:
                route.fulfill(status=500, content_type="text/html; charset=utf-8", body="<p>Ошибка загрузки</p>")
            else:
                variant = query.get("fixture", [""])[0]
                html = {"user": other_user, "tenant": other_tenant}.get(variant, chats[task_id])
                if task_id == TURN and len(turn_requests) == 2:
                    html = chats[BOUND]
                route.fulfill(content_type="text/html; charset=utf-8", body=html)
        else:
            route.fulfill(json={"preferences": {"popup": False}, "decisions": [], "runs": [], "materials": []})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": width, "height": 844}, has_touch=width < 640, color_scheme=theme)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.add_init_script(f"localStorage.setItem('theme','{theme}')")
        page.route("**/*", serve)

        def open_task(i):
            page.goto(f"https://task.test/web/tasks/{i}")
            expect(page.get_by_text("Помощник по задаче", exact=True)).to_have_count(0)
            page.get_by_role("tab", name="Чат с агентом").click()
            return page.frame_locator("[data-hub-agent-frame]")

        frame = open_task(EMPTY)
        banner = frame.locator(BANNER)
        expect(banner).to_be_visible()
        dismiss = banner.get_by_role("button", name="Скрыть подсказку «Помощник по задаче»")
        assert dismiss.evaluate("e => getComputedStyle(e).borderTopWidth === '0px'")
        history = frame.get_by_role("log")
        draft = frame.locator("#chat-message-input")
        draft.fill("Черновик пользователя")
        dismiss.press("Enter")
        expect(banner).to_be_hidden()
        expect(history).to_be_focused()
        expect(draft).to_have_value("Черновик пользователя")
        expect(open_task(EMPTY).get_by_role("log")).to_be_visible()
        expect(frame.locator(BANNER)).to_be_hidden()
        expect(open_task(SECOND).locator(BANNER)).to_be_visible()
        populated = open_task(EXISTING)
        expect(populated.locator(".chat-row-user .chat-bubble-user .whitespace-pre-wrap")).to_have_count(39)
        expect(populated.locator(BANNER)).to_have_count(0)
        already_bound = open_task(BOUND)
        expect(already_bound.get_by_role("log")).to_be_visible()
        expect(already_bound.locator(BANNER)).to_have_count(0)
        denied = open_task(DENIED)
        expect(denied.locator("[data-chat-conversation-unavailable]")).to_be_visible()
        expect(denied.locator(BANNER)).to_have_count(0)
        failed = open_task(FAILED)
        expect(failed.get_by_text("Ошибка загрузки")).to_be_visible()
        expect(failed.locator(BANNER)).to_have_count(0)
        for variant in ("user", "tenant"):
            page.goto(f"https://task.test/web/chat?conversation=task:{EMPTY}&embedded=1&fixture={variant}")
            expect(page.locator(BANNER)).to_be_visible()
        assert not turn_requests
        turn = open_task(TURN)
        expect(turn.locator(BANNER)).to_be_visible()
        turn_input = turn.locator("#chat-message-input")
        turn_input.fill("Синтетическая реплика")
        expect(turn.locator(BANNER)).to_be_visible()
        turn.get_by_role("button", name="Отправить сообщение").click()
        expect(turn.get_by_text("Синтетический отказ", exact=True)).to_be_visible()
        expect(turn.locator(BANNER)).to_be_visible()
        expect(turn_input).to_have_value("Синтетическая реплика")
        turn_input.fill("/stop")
        turn.get_by_role("button", name="Отправить сообщение").click()
        expect(turn.locator(".chat-row-user")).to_have_count(0)
        expect(turn.get_by_role("button", name="Отправить сообщение")).to_be_enabled()
        expect(turn.locator(BANNER)).to_be_hidden()
        assert turn_requests == [["Синтетическая реплика"], ["/stop"]]
        expect(open_task(TURN).get_by_role("log")).to_be_visible()
        expect(turn.locator(BANNER)).to_have_count(0)
        page.goto("https://task.test/web/chat")
        expect(page.locator(BANNER)).to_have_count(0)
        assert not non_get and not errors, (non_get, errors)
        browser.close()


@pytest.mark.parametrize(
    ("width", "height", "theme", "drawer", "active_run"),
    [
        (390, 844, "dark", False, False),
        (390, 844, "light", True, False),
        (844, 390, "dark", True, False),
        (844, 390, "dark", True, True),
        (844, 390, "light", False, False),
        (1440, 1100, "light", False, False),
    ],
)
def test_task_tab_uses_the_available_height_and_scrolls_only_history(width, height, theme, drawer, active_run):
    alpine = Path(environ.get("T151_ALPINE_JS", "/nonexistent/alpine.js"))
    if not alpine.is_file():
        pytest.skip("Set T151_ALPINE_JS to Alpine 3.14.1 as pinned in base.html")
    tailwind = Path(environ.get("T151_TAILWIND_JS", "/nonexistent/tailwind.js"))
    if not tailwind.is_file():
        pytest.skip("Set T151_TAILWIND_JS to the Tailwind browser script used by base.html")
    chats = {i: chat_page(i) for i in (EMPTY, EXISTING)}
    non_get = []

    def serve(route):
        url = urlsplit(route.request.url)
        query = parse_qs(url.query)
        if route.request.method != "GET":
            non_get.append(route.request.url)
            route.abort()
        elif "alpinejs@" in url.path:
            route.fulfill(path=alpine, content_type="application/javascript")
        elif url.netloc == "cdn.tailwindcss.com":
            route.fulfill(path=tailwind, content_type="application/javascript")
        elif url.netloc != "task.test":
            route.fulfill(
                content_type="application/javascript",
                body="window.marked={setOptions(){},parse:s=>s};",
            )
        elif url.path.startswith("/static/"):
            asset = ROOT / "app" / url.path.lstrip("/")
            route.fulfill(path=asset) if asset.is_file() else route.fulfill(status=404)
        elif url.path.endswith("/runs/44/status"):
            assert active_run
            route.fulfill(
                json={"ok": True, "run_id": 44, "status": "running", "status_label": "Выполняется", "terminal": False}
            )
        elif url.path.startswith("/web/tasks/") and url.path.rsplit("/", 1)[-1].isdigit():
            i = int(url.path.rsplit("/", 1)[-1])
            embedded = "embedded" in query
            html = render_task(
                query={"embedded": "1"} if embedded else {"edit": "1"},
                embedded=embedded,
                active_run=active_run and embedded,
            )
            html = html.replace(f"task:{EMPTY}", f"task:{i}")
            route.fulfill(content_type="text/html; charset=utf-8", body=html)
        elif url.path == "/web/tasks":
            task_id = query["id"][0]
            launcher = f'<a href="/web/tasks/{task_id}" data-unified-task-editor>Открыть карточку</a>'
            html = render_task().replace(
                '<header class="shell-page-heading">', launcher + '<header class="shell-page-heading">'
            )
            # This fixture reuses the real editor dialog and its navigation script.
            route.fulfill(content_type="text/html; charset=utf-8", body=html)
        elif url.path == "/web/chat":
            i = int(query["conversation"][0].split(":")[1])
            assert query["embedded"] == ["1"]
            route.fulfill(content_type="text/html; charset=utf-8", body=chats[i])
        else:
            route.fulfill(json={"preferences": {"popup": False}, "decisions": [], "runs": [], "materials": []})

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": width, "height": height}, has_touch=width < 1024, color_scheme=theme)
        page.add_init_script(f"localStorage.setItem('theme','{theme}')")
        page.route("**/*", serve)

        for i in (EMPTY, EXISTING):
            if drawer:
                page.goto(f"https://task.test/web/tasks?id={i}")
                page.get_by_role("link", name="Открыть карточку").click()
                # The tab is a valid standalone link until the deferred drawer
                # listeners are installed in this freshly navigated document.
                page.wait_for_function(
                    """() => {
                        const doc = document.querySelector("[data-unified-editor-dialog] > iframe")?.contentDocument;
                        return doc?.readyState === "complete" && doc.body.dataset.embedded === "1";
                    }"""
                )
                task = page.frame_locator("[data-unified-editor-dialog] > iframe")
            else:
                page.goto(f"https://task.test/web/tasks/{i}?edit=1#task-editor-summary")
                task = page
            card = task.locator("[data-task-drawer-root]")
            frame = task.frame_locator("[data-hub-agent-frame]")
            launcher = page.locator("[data-chat-dock-toggle]")
            if not drawer:
                expect(launcher).to_be_visible()
            task.get_by_role("tab", name="Чат с агентом").click()
            if not drawer:
                expect(launcher).to_be_hidden()
            history = frame.get_by_role("log")
            expect(history).to_be_visible()
            send = frame.get_by_role("button", name="Отправить сообщение")
            expect(frame.locator("label[for='chat-message-input']")).to_have_css("position", "absolute")
            if active_run:
                footer = task.locator("[data-task-run-footer]")
                expect(footer.get_by_text("Выполняется")).to_be_visible()
                assert card.evaluate(
                    """e => {
                    const main = e.closest('main');
                    main.scrollTop = main.scrollHeight;
                    return main.scrollTop > 0;
                }"""
                )
                expect(send).to_be_in_viewport(ratio=0.99)
                send_bounds = send.bounding_box()
                assert send_bounds["y"] + send_bounds["height"] <= footer.bounding_box()["y"]
            else:
                expect(send).to_be_in_viewport(ratio=0.99)
                assert card.evaluate(
                    """card => {
                        const main = card.closest('main');
                        const iframe = card.querySelector('[data-hub-agent-frame]');
                        const lastLine = main.getBoundingClientRect().bottom - parseFloat(getComputedStyle(main).paddingBottom) -
                            parseFloat(getComputedStyle(iframe.closest('.task-drawer-shell')).paddingBottom);
                        return Math.abs(lastLine - iframe.getBoundingClientRect().bottom) < 2 &&
                            main.scrollHeight <= main.clientHeight + 1 &&
                            getComputedStyle(iframe).backgroundColor === 'rgba(0, 0, 0, 0)';
                    }"""
                )
            assert history.evaluate(
                """e => {
                    const style = getComputedStyle(e);
                    return style.backgroundColor === 'rgba(0, 0, 0, 0)' && style.borderTopWidth === '0px';
                }"""
            )
            if width < height and width < 768 and not drawer:
                assert card.evaluate("e => getComputedStyle(e.closest('main')).paddingBottom === '74px'")
            assert send.evaluate(
                """button => {
                    const doc = button.ownerDocument;
                    const r = button.getBoundingClientRect();
                    const hint = doc.querySelector('#chat-input-hint');
                    const visibleHint = getComputedStyle(hint).position !== 'absolute';
                    const form = button.closest('form');
                    const bottom = (visibleHint ? hint : form).getBoundingClientRect().bottom;
                    const transparent = ['html','body','.shell-content','.chat-window'].every(
                        s => getComputedStyle(doc.querySelector(s)).backgroundColor === 'rgba(0, 0, 0, 0)');
                    return transparent && r.top >= 0 && r.bottom <= bottom &&
                        Math.abs(bottom - doc.documentElement.clientHeight) < 6 &&
                        doc.documentElement.scrollHeight <= doc.documentElement.clientHeight + 1 &&
                        getComputedStyle(form).backgroundColor !== 'rgba(0, 0, 0, 0)';
                }"""
            )
            if i == EMPTY:
                if active_run:
                    card.evaluate("e => e.closest('main').scrollTop = 0")
                expect(frame.locator(BANNER)).to_be_in_viewport()
                assert history.evaluate("e => getComputedStyle(e).backgroundColor === 'rgba(0, 0, 0, 0)'")
            else:
                expect(frame.locator(".chat-row-user")).to_have_count(39)
                assert frame.locator(".chat-bubble-user").first.evaluate(
                    "e => getComputedStyle(e).backgroundColor !== 'rgba(0, 0, 0, 0)'"
                )
                before = send.bounding_box()
                assert history.evaluate(
                    """e => {
                        e.scrollTop = 0;
                        e.scrollTop = 300;
                        return e.scrollTop > 0 && e.ownerDocument.scrollingElement.scrollTop === 0;
                    }"""
                )
                assert send.bounding_box() == before

            task.get_by_role("tab", name="Редактировать").click()
            expect(task.locator("[data-hub-tab-pane='edit']")).to_be_visible()
            expect(task.locator("[data-hub-agent-frame]")).to_be_hidden()
            if not drawer:
                expect(launcher).to_be_visible()
            assert card.evaluate("e => getComputedStyle(e.closest('main')).overflowY !== 'hidden'")
        assert non_get == []
        browser.close()
