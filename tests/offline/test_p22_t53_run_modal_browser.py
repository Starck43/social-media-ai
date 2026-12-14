"""Chromium exercises production templates/JS with controlled HTTP receipts, no provider or DB."""

import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader

sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
__source_only__ = True
ROOT = Path(os.environ.get("TASK_RUN_CANDIDATE_ROOT", Path(__file__).resolve().parents[2]))


def test_reauth_outcome_links_directly_to_vk():
    spec = importlib.util.spec_from_file_location("task_run_outcomes", ROOT / "app/services/task_run_outcomes.py")
    outcomes = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(outcomes)
    outcome = outcomes.run_outcome(
        SimpleNamespace(status="failed", result={"code": "reauth_required", "auth_provider": "vk"})
    )
    assert outcome["auth_url"] == "/connections/vk/authorize"
    assert outcomes.auth_reconnect("task_authorization_lost")["auth_url"] == "/web/settings?tab=connections"


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as runtime:
        instance = runtime.chromium.launch(channel="chromium", headless=True)
        yield instance
        instance.close()


@pytest.fixture
def page(browser):
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    cards = []
    for task_id in (1, 2):
        item = dict(
            id=task_id,
            title=f"Task {task_id}",
            description="",
            status="todo",
            status_label="Ожидает",
            priority="medium",
            priority_label="Обычный",
            visibility_label="Личная",
            href=f"/web/tasks/{task_id}",
            delegable=False,
            has_scenario=True,
            run_revision=1,
            due_at=None,
            due_date=None,
            next_run_at=None,
            latest_run=None,
            version=1,
        )
        cards.append(env.get_template("web/_task_item_card.html").render(item=item, csrf="test", run_key="original"))
    html = (
        '<meta charset="utf-8"><ul>' + "".join(cards) + "</ul>" + env.get_template("web/_task_run_modal.html").render()
    )
    context = browser.new_context(reduced_motion="reduce")
    context.route(
        "**/*",
        lambda route: (
            route.fulfill(content_type="text/html", body=html)
            if route.request.url == "http://task.test/"
            else (
                route.fulfill(content_type="text/html", body="VK authorization")
                if route.request.url == "http://task.test/connections/vk/authorize"
                else (
                    route.fulfill(content_type="text/html", body="Task results")
                    if route.request.url in {"http://task.test/web/tasks/1/results", "http://task.test/web/tasks/2/results"}
                    else route.abort()
                )
            )
        ),
    )
    page = context.new_page()
    page.set_default_timeout(3000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto("http://task.test/")
    page.clock.install()
    page.add_style_tag(path=str(ROOT / "app/static/css/task-run-modal.css"))
    page.evaluate(r"""() => {
        window.calls = [];
        window.runStates = {};
        window.pendingPosts = {};
        window.deferTask = null;
        window.failPoll = false;
        window.admissionStatus = 'pending';
        window.admissionError = null;
        window.partialRun = false;
        window.fetch = async (url, options = {}) => {
            const post = options.method === 'POST';
            const id = Number(String(url).match(/tasks\/(\d+)/)[1]);
            window.calls.push({url: String(url), post, key: post ? options.body.get('request_key') : null});
            if (post && String(url).includes('/cancel')) {
                const runId = Number(String(url).match(/runs\/(\d+)/)[1]);
                window.runStates[runId] = 'cancelled';
                return new Response(JSON.stringify({
                    ok: true, run_id: runId, status: 'cancelled', status_label: 'Отменён',
                    terminal: true, status_url: `/web/tasks/${id}/runs/${runId}/status`,
                    task_url: `/web/tasks/${id}`
                }));
            }
            if (post && window.admissionError) {
                return new Response(JSON.stringify(window.admissionError), {status: 409});
            }
            if (post) {
                const count = window.calls.filter(c => c.post && !c.url.includes('/cancel') && c.url === String(url)).length;
                const runId = id * 10 + count - 1;
                const data = {ok: true, run_id: runId, status: window.admissionStatus, task_url: `/web/tasks/${id}`,
                    status_url: `/web/tasks/${id}/runs/${runId}/status`,
                    cancel_url: `/web/tasks/${id}/runs/${runId}/cancel`, can_cancel: true};
                if (window.deferTask === id) await new Promise(resolve => { window.pendingPosts[id] = resolve; });
                return new Response(JSON.stringify(data));
            }
            if (window.failPoll) return new Response('', {status: 503});
            const runId = Number(String(url).match(/runs\/(\d+)/)[1]);
            const status = window.runStates[runId] || 'running';
            const terminal = status === 'done' || status === 'cancelled' || status === 'failed';
            return new Response(JSON.stringify({ok: true, run_id: runId, title: `Run ${runId}`, status,
                terminal, can_cancel: !terminal, cancel_url: `/web/tasks/${id}/runs/${runId}/cancel`,
                status_label: status === 'cancelled' ? 'Отменён' : status,
                tone: status === 'done' ? (window.partialRun ? 'warning' : 'ok') : (status === 'cancelled' ? 'quiet' : 'live'),
                outcome_title: status === 'cancelled' ? 'Отменён' : `finished ${runId}`, outcome_message: 'confirmed',
                task_url: `/web/tasks/${id}`,
                combined_progress: window.combinedProgress || null,
                html: `<p>run ${runId} ${status}</p>` + (status === 'failed'
                    ? '<a href="/connections/vk/authorize" target="_blank" rel="noopener noreferrer">Обновить подключение</a>' : '')}));
        };
    }""")
    page.add_script_tag(path=str(ROOT / "app/static/js/task-run-modal.js"))
    yield page
    assert errors == []
    context.close()


def submit(page, task_id):
    page.evaluate(
        "id => document.querySelector(`[data-task-row='${id}'] form[data-task-run-form]`).requestSubmit()", task_id
    )


def close(page):
    page.locator("[data-task-run-modal] [data-task-run-close]").first.click()


def test_live_control_opens_progress_and_terminal_launch_gets_a_new_key(page):
    submit(page, 1)
    page.wait_for_function(
        "document.querySelector('[data-task-run-modal-body]').textContent.includes('run 10 running')"
    )
    assert "Выполняется" in page.locator("[data-task-row='1'] .task-hub-row-actions").inner_text()
    close(page)
    page.evaluate("runStates[10] = 'done'")
    submit(page, 1)
    page.wait_for_function("document.querySelector('[data-task-run-modal-body]').textContent.includes('run 10 done')")
    assert page.evaluate("calls.filter(c => c.post).length") == 1
    submit(page, 1)
    page.wait_for_function("calls.filter(c => c.post).length === 2")
    keys = page.evaluate("calls.filter(c => c.post).map(c => c.key)")
    assert keys[0] != keys[1]


def test_close_button_while_launch_is_unconfirmed_then_minimize_when_admitted(page):
    page.evaluate("deferTask = 1")
    submit(page, 1)
    page.wait_for_function("pendingPosts[1] !== undefined")
    footer = page.locator(".task-run-modal-foot")
    assert footer.get_by_role("button", name="Закрыть").is_visible()
    assert not footer.locator("[data-task-run-note]").is_visible()
    assert page.locator(".task-run-modal-close").get_attribute("aria-label") == "Закрыть окно запуска"

    page.evaluate("pendingPosts[1]()")
    page.wait_for_function(
        "document.querySelector('[data-task-run-modal-body]').textContent.includes('run 10 running')"
    )
    assert footer.get_by_role("button", name="Свернуть").is_visible()
    assert footer.locator("[data-task-run-note]").is_visible()
    assert page.locator(".task-run-modal-close").get_attribute("aria-label") == "Свернуть окно запуска"


def test_admitted_queued_run_offers_minimize_even_if_first_poll_fails(page):
    page.evaluate("failPoll = true")
    submit(page, 1)
    page.wait_for_function("document.querySelector('.task-run-modal-network') !== null")
    footer = page.locator(".task-run-modal-foot")
    assert footer.get_by_role("button", name="Свернуть").is_visible()
    assert footer.locator("[data-task-run-note]").is_visible()


def test_unconfirmed_run_status_does_not_offer_minimize(page):
    page.evaluate("""() => {
        failPoll = true;
        const button = document.createElement('button');
        button.dataset.taskRunOpen = '';
        button.dataset.taskRunStatusUrl = '/web/tasks/1/runs/10/status';
        button.dataset.taskRunTaskUrl = '/web/tasks/1';
        document.body.append(button);
        button.click();
    }""")
    page.wait_for_function("document.querySelector('.task-run-modal-network') !== null")
    footer = page.locator(".task-run-modal-foot")
    assert footer.get_by_role("button", name="Закрыть").is_visible()
    assert not footer.locator("[data-task-run-note]").is_visible()
    assert not footer.get_by_role("button", name="Остановить работу").is_visible()


def test_close_button_and_note_follow_run_lifecycle(page):
    submit(page, 1)
    page.wait_for_function(
        "document.querySelector('[data-task-run-modal-body]').textContent.includes('run 10 running')"
    )
    footer = page.locator(".task-run-modal-foot")
    assert footer.get_by_role("button", name="Свернуть").is_visible()
    assert footer.locator("[data-task-run-note]").is_visible()

    page.evaluate("runStates[10] = 'done'")
    page.clock.run_for(3100)
    page.wait_for_function("document.querySelector('[data-task-run-modal-body]').textContent.includes('run 10 done')")
    assert footer.get_by_role("button", name="Закрыть").is_visible()
    assert not footer.locator("[data-task-run-note]").is_visible()
    assert page.locator(".task-run-modal-close").get_attribute("aria-label") == "Закрыть окно запуска"
    footer.get_by_role("button", name="Закрыть").click()
    assert not page.locator("[data-task-run-modal]").evaluate("el => el.open")

    submit(page, 1)
    page.wait_for_function(
        "document.querySelector('[data-task-run-modal-body]').textContent.includes('run 11 running')"
    )
    assert footer.get_by_role("button", name="Свернуть").is_visible()
    assert footer.locator("[data-task-run-note]").is_visible()
    assert page.locator(".task-run-modal-close").get_attribute("aria-label") == "Свернуть окно запуска"


def test_completed_run_offers_standalone_results_and_resets_for_next_run(page):
    submit(page, 1)
    page.wait_for_function("document.querySelector('[data-task-run-modal-body]').textContent.includes('run 10 running')")
    footer = page.locator(".task-run-modal-foot")
    assert footer.get_by_role("link", name="Посмотреть результат").count() == 0

    page.evaluate("runStates[10] = 'done'")
    page.clock.run_for(3100)
    page.wait_for_function("document.querySelector('[data-task-run-modal-body]').textContent.includes('run 10 done')")
    results = footer.get_by_role("link", name="Посмотреть результат")
    assert results.is_visible()
    assert results.get_attribute("href") == "/web/tasks/1/results"
    assert footer.get_by_role("button", name="Закрыть").is_visible()

    close(page)
    submit(page, 2)
    page.wait_for_function("document.querySelector('[data-task-run-modal-body]').textContent.includes('run 20 running')")
    assert footer.get_by_role("link", name="Посмотреть результат").count() == 0
    page.evaluate("runStates[20] = 'done'")
    page.clock.run_for(3100)
    page.wait_for_function("document.querySelector('[data-task-run-modal-body]').textContent.includes('run 20 done')")
    results = footer.get_by_role("link", name="Посмотреть результат")
    assert results.get_attribute("href") == "/web/tasks/2/results"
    results.click()
    page.wait_for_url("http://task.test/web/tasks/2/results")


def test_partially_completed_run_offers_results(page):
    page.evaluate("runStates[10] = 'done'; partialRun = true")
    submit(page, 1)
    page.wait_for_function("document.querySelector('[data-task-run-modal-body]').textContent.includes('run 10 done')")
    assert page.locator(".task-run-modal-foot").get_by_role(
        "link", name="Посмотреть результат"
    ).get_attribute("href") == "/web/tasks/1/results"


def test_unsuccessful_terminal_run_does_not_offer_results(page):
    page.evaluate("runStates[10] = 'failed'")
    submit(page, 1)
    page.wait_for_function("document.querySelector('[data-task-run-modal-body]').textContent.includes('run 10 failed')")
    assert page.locator(".task-run-modal-foot").get_by_role("link", name="Посмотреть результат").count() == 0


def test_error_actions_live_in_the_footer_and_authorization_is_linked_in_the_body(page):
    page.evaluate("""() => {
            admissionError = {
                ok: false, code: 'reauth_required',
                title: 'Нужно заново подключить доступ к источнику',
                message: 'Сохранённая авторизация истекла, поэтому запуск не начат.',
                hint: 'Сохранённая авторизация истекла. Откройте задачу и обновите подключение источника.',
                auth_url: '/connections/vk/authorize', auth_label: 'Обновить подключение',
                task_url: '/web/tasks/1',
            };
        }""")
    submit(page, 1)
    page.wait_for_function("document.querySelector('.task-run-modal-error') !== null")
    body = page.locator("[data-task-run-modal-body]")
    footer = page.locator(".task-run-modal-foot")

    assert body.get_by_role("link", name="Открыть задачу").count() == 0
    assert body.get_by_role("button", name="Повторить").count() == 0
    assert body.get_by_role("link", name="Обновить подключение").count() == 1
    assert footer.get_by_role("link", name="Открыть задачу").count() == 1
    assert footer.get_by_role("button", name="Повторить").count() == 1
    assert footer.get_by_role("button", name="Закрыть").count() == 1
    assert not footer.locator("[data-task-run-note]").is_visible()

    link = body.get_by_role("link", name="Обновить подключение")
    assert link.get_attribute("href") == "/connections/vk/authorize"
    assert link.get_attribute("target") == "_blank"
    assert "noopener" in link.get_attribute("rel")
    with page.expect_popup() as popup_info:
        link.click()
    popup = popup_info.value
    popup.wait_for_url("http://task.test/connections/vk/authorize")
    assert page.url == "http://task.test/"
    assert body.locator("iframe").count() == 0
    popup.close()

    page.evaluate("admissionError = null")
    footer.get_by_role("button", name="Повторить").click()
    page.wait_for_function("calls.filter(c => c.post).length === 2")
    page.wait_for_function("document.querySelector('[data-task-run-modal-body]').textContent.includes('run 11')")


def test_terminal_run_reconnect_opens_vk_authorization(page):
    page.evaluate("runStates[10] = 'failed'")
    submit(page, 1)
    page.wait_for_function("document.querySelector('[data-task-run-modal-body]').textContent.includes('run 10 failed')")
    link = page.get_by_role("link", name="Обновить подключение")
    assert link.get_attribute("href") == "/connections/vk/authorize"
    with page.expect_popup() as popup_info:
        link.click()
    popup = popup_info.value
    popup.wait_for_url("http://task.test/connections/vk/authorize")
    assert page.url == "http://task.test/"
    assert page.locator("[data-task-run-modal-body] iframe").count() == 0
    popup.close()


def test_second_run_keeps_the_first_background_completion_toast(page):
    submit(page, 1)
    page.wait_for_function("document.querySelector('[data-task-run-modal-body]').textContent.includes('run 10')")
    close(page)
    submit(page, 2)
    page.wait_for_function("document.querySelector('[data-task-run-modal-body]').textContent.includes('run 20')")
    page.evaluate("runStates[10] = 'done'; runStates[20] = 'done'")
    page.clock.run_for(5100)
    toasts = page.locator("[data-task-run-toasts]").inner_text()
    assert "finished 10" in toasts and "finished 20" in toasts
    assert "run 20 done" in page.locator("[data-task-run-modal-body]").inner_text()


def test_late_admission_cannot_replace_the_selected_run(page):
    page.evaluate("deferTask = 1")
    submit(page, 1)
    page.wait_for_function("pendingPosts[1] !== undefined")
    close(page)
    submit(page, 2)
    page.wait_for_function("document.querySelector('[data-task-run-modal-body]').textContent.includes('run 20')")
    page.evaluate("pendingPosts[1]()")
    page.wait_for_function("calls.some(c => !c.post && c.url.includes('/runs/10/'))")
    assert "run 20" in page.locator("[data-task-run-modal-body]").inner_text()
    page.evaluate("runStates[10] = 'done'")
    page.clock.run_for(5100)
    assert "finished 10" in page.locator("[data-task-run-toasts]").inner_text()


def test_failed_poll_preserves_the_last_confirmed_state_and_recovers(page):
    submit(page, 1)
    page.wait_for_function(
        "document.querySelector('[data-task-run-modal-body]').textContent.includes('run 10 running')"
    )
    page.evaluate("failPoll = true")
    page.clock.run_for(3100)
    assert "run 10 running" in page.locator("[data-task-run-modal-body]").inner_text()
    assert "Нет связи" in page.locator("[data-task-run-modal-body]").inner_text()
    assert "Выполняется" in page.locator("[data-task-row='1'] .task-hub-row-actions").inner_text()
    page.evaluate("failPoll = false; runStates[10] = 'done'")
    page.clock.run_for(3100)
    assert "run 10 done" in page.locator("[data-task-run-modal-body]").inner_text()
    assert page.locator(".task-run-modal-network").count() == 0


def test_calendar_renders_the_modal_and_its_assets():
    env = Environment(
        loader=ChoiceLoader(
            [
                DictLoader({"web/base.html": "{% block extra_head %}{% endblock %}{% block content %}{% endblock %}"}),
                FileSystemLoader(ROOT / "app/web/templates"),
            ]
        ),
        autoescape=True,
    )
    env.globals["static_v"] = lambda path: f"/static/{path}"
    html = env.get_template("web/task_calendar.html").render(
        page={},
        task_cards={},
        providers=[],
        year=2026,
        month=12,
        today="2026-12-07",
        decisions={"items": [], "total": 0},
        can_create=False,
        can_assist=False,
        request=SimpleNamespace(query_params={}),
    )
    assert 'src="/static/js/task-run-modal.js"' in html
    assert 'href="/static/css/task-run-modal.css"' in html
    assert 'href="/static/css/task-run-progress.css"' in html
    assert "data-task-run-modal" in html


def test_terminal_admission_is_not_presented_as_running_when_the_status_poll_fails(page):
    page.evaluate("admissionStatus = 'skipped'; failPoll = true")
    submit(page, 1)
    page.wait_for_function("document.querySelector('.task-run-modal-network') !== null")
    assert "Выполняется" not in page.locator("[data-task-row='1'] .task-hub-row-actions").inner_text()
    assert "Запустить" in page.locator("[data-task-row='1'] .task-hub-row-actions").inner_text()


def test_non_structured_server_error_shows_http_code_and_recovery_hint(page):
    page.evaluate("admissionError = {detail: [{msg: 'Field required'}]}")
    submit(page, 1)
    page.wait_for_function("document.querySelector('.task-run-modal-error') !== null")
    error_text = page.locator("[data-task-run-modal-body] .task-run-modal-error").inner_text()
    assert "Запуск не начат" in error_text
    assert "Сервер ответил кодом 409." in error_text
    assert "Обновите страницу и попробуйте снова." in error_text


def test_embedded_modal_hides_close_x_and_open_link_in_browser(browser):
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    html = '<meta charset="utf-8">' + env.get_template("web/_task_run_modal.html").render(embedded_editor=True)
    context = browser.new_context(reduced_motion="reduce")
    context.route(
        "**/*",
        lambda route: (
            route.fulfill(content_type="text/html", body=html)
            if route.request.url == "http://task.test/"
            else route.abort()
        ),
    )
    embedded_page = context.new_page()
    embedded_page.goto("http://task.test/")
    embedded_page.add_style_tag(path=str(ROOT / "app/static/css/task-run-modal.css"))
    embedded_page.evaluate("document.querySelector('[data-task-run-modal]').showModal()")
    assert embedded_page.locator(".task-run-modal-back").is_visible()
    assert not embedded_page.locator(".task-run-modal-close").is_visible()
    assert not embedded_page.locator("[data-task-run-task-link]").is_visible()
    context.close()


def test_running_task_offers_stop_instead_of_open_and_cancels_run(page):
    submit(page, 1)
    page.wait_for_function(
        "document.querySelector('[data-task-run-modal-body]').textContent.includes('run 10 running')"
    )
    footer = page.locator(".task-run-modal-foot")
    assert footer.get_by_role("button", name="Остановить работу").is_visible()
    assert not footer.get_by_role("link", name="Открыть задачу").is_visible()

    close(page)
    # Clicking "Выполняется" re-opens modal with stop prompt
    page.locator("[data-task-row='1'] form[data-task-run-form] button[type='submit']").click()
    assert page.locator("[data-task-run-modal]").evaluate("el => el.open") is True
    assert "остановить работу" in footer.locator("[data-task-run-note]").inner_text().lower()
    footer.get_by_role("button", name="Остановить работу").click()
    page.wait_for_function(
        "document.querySelector('[data-task-run-modal-body]').textContent.includes('run 10 cancelled')"
    )
    assert page.evaluate("calls.some(c => c.post && c.url.includes('/runs/10/cancel'))") is True
    assert footer.get_by_role("button", name="Закрыть").is_visible()
    assert not footer.locator("[data-task-run-note]").is_visible()
    assert "Запустить" in page.locator("[data-task-row='1'] .task-hub-row-actions").inner_text()


def test_embedded_drawer_uses_minimalist_footer_instead_of_nested_modal(browser):
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    html = (
        '<meta charset="utf-8"><body data-embedded="1">'
        '<form method="post" action="/web/tasks/5/run" data-task-run-form '
        'data-task-run-title="#5: Мониторинг" data-task-run-task-url="/web/tasks/5">'
        '<input type="hidden" name="_csrf" value="tok"><input type="hidden" name="request_key" value="k1">'
        '<button type="submit">Выполнить сейчас</button></form>'
        '<aside class="task-run-embedded-footer" data-task-run-footer data-task-url="/web/tasks/5" '
        'data-task-title="#5: Мониторинг" data-csrf="tok" hidden>'
        '<div class="task-run-ef-main"><div class="task-run-ef-head">'
        '<span class="task-run-ef-title" data-task-run-ef-title></span>'
        '<span class="task-run-ef-pct" data-task-run-ef-pct></span></div>'
        '<div class="task-run-ef-track" data-task-run-ef-track data-stages="1"><div class="task-run-ef-fill" data-task-run-ef-fill></div></div>'
        '<p class="task-run-ef-detail" data-task-run-ef-detail hidden></p></div>'
        '<div class="task-run-ef-actions">'
        '<button type="button" data-task-run-ef-stop hidden aria-label="Прервать" title="Прервать">'
        '<svg class="task-run-ef-stop-icon" viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">'
        '<rect x="3" y="3" width="10" height="10" rx="2" fill="currentColor"/></svg></button>'
        '<button type="button" data-task-run-ef-dismiss hidden>×</button>'
        "</div></aside>" + env.get_template("web/_task_run_modal.html").render(embedded_editor=True) + "</body>"
    )
    context = browser.new_context(reduced_motion="reduce")
    context.route(
        "**/*",
        lambda route: (
            route.fulfill(content_type="text/html", body=html)
            if route.request.url == "http://task.test/"
            else route.abort()
        ),
    )
    p = context.new_page()
    p.set_default_timeout(3000)
    p.goto("http://task.test/")
    p.add_style_tag(path=str(ROOT / "app/static/css/task-run-modal.css"))
    p.evaluate(r"""() => {
        window.cancelled = false;
        window.runStatus = 'running';
        window.fetch = async (url, options = {}) => {
            if (options.method === 'POST' && String(url).includes('/cancel')) {
                window.cancelled = true;
                window.runStatus = 'cancelled';
                return new Response(JSON.stringify({ok: true, run_id: 50, status: 'cancelled', status_label: 'Отменён', terminal: true}));
            }
            if (options.method === 'POST') {
                return new Response(JSON.stringify({
                    ok: true, run_id: 50, status: 'running',
                    status_url: '/web/tasks/5/runs/50/status',
                    cancel_url: '/web/tasks/5/runs/50/cancel',
                    can_cancel: true, task_url: '/web/tasks/5'
                }));
            }
            const terminal = window.runStatus === 'cancelled';
            return new Response(JSON.stringify({
                ok: true, run_id: 50, status: window.runStatus, terminal,
                can_cancel: !terminal, cancel_url: '/web/tasks/5/runs/50/cancel',
                status_label: terminal ? 'Отменён' : 'Выполняется',
                tone: terminal ? 'quiet' : 'live',
                outcome_title: terminal ? 'Отменён' : 'Выполняется', outcome_message: '',
                task_url: '/web/tasks/5',
                combined_progress: {
                    title: terminal ? 'Работа остановлена' : 'Этап 2/2 · Анализ данных',
                    detail: terminal ? '' : 'Обработано 3 из 6 записей',
                    percent: 75, stages: 2, stage_labels: ['Сбор', 'Анализ'],
                    state: window.runStatus, live: !terminal
                },
                html: ''
            }));
        };
    }""")
    p.add_script_tag(path=str(ROOT / "app/static/js/task-run-modal.js"))
    p.get_by_role("button", name="Выполнить сейчас").click()
    p.wait_for_function("document.querySelector('[data-task-run-ef-title]').textContent.includes('Этап 2/2')")
    assert p.locator("[data-task-run-modal]").evaluate("el => el.open") is False
    assert p.locator("[data-task-run-footer]").is_visible()
    assert p.locator("[data-task-run-ef-pct]").inner_text() == "75%"
    assert p.locator("[data-task-run-ef-track]").get_attribute("data-stages") == "2"
    assert p.locator("[data-task-run-ef-stop] svg").count() == 1
    p.get_by_role("button", name="Прервать").click()
    p.wait_for_function(
        "window.cancelled === true && document.querySelector('[data-task-run-ef-title]').textContent.includes('остановлена')"
    )
    assert p.locator("[data-task-run-ef-dismiss]").is_visible()
    context.close()


def test_recovery_opens_only_the_target_connector(browser):
    context = browser.new_context()
    try:
        page = context.new_page()
        html = (
            '<div data-p12-connectors="workspace-connectors">'
            + "".join(
                f'<article id="conn-ws-{key}" data-connector-platform="{key}"><button aria-expanded="false" aria-controls="body-{key}" data-connector-toggle></button><div id="body-{key}" class="settings-connector-body" hidden>Connect</div></article>'
                for key in ("vk", "email", "yandex_disk")
            )
            + "</div>"
        )
        page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
        page.goto("http://task.test/web/settings?tab=connections#conn-ws-email")
        page.add_script_tag(path=str(ROOT / "app/static/js/settings.js"))
        assert page.locator("#body-email").is_visible()
        assert page.locator("#body-vk").is_hidden() and page.locator("#body-yandex_disk").is_hidden()
        page.evaluate("location.hash='conn-ws-yandex_disk'")
        page.locator("#body-yandex_disk").wait_for(state="visible", timeout=2000)
        assert page.locator("#body-vk").is_hidden()
    finally:
        context.close()
