"""Chromium exercises production templates/JS with controlled HTTP receipts, no provider or DB."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader

sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
__source_only__ = True
ROOT = Path(os.environ.get("TASK_RUN_CANDIDATE_ROOT", Path(__file__).resolve().parents[2]))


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
            else route.abort()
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
        window.fetch = async (url, options = {}) => {
            const post = options.method === 'POST';
            const id = Number(String(url).match(/tasks\/(\d+)/)[1]);
            window.calls.push({url: String(url), post, key: post ? options.body.get('request_key') : null});
            if (post && window.admissionError) {
                return new Response(JSON.stringify(window.admissionError), {status: 409});
            }
            if (post) {
                const count = window.calls.filter(c => c.post && c.url === String(url)).length;
                const runId = id * 10 + count - 1;
                const data = {ok: true, run_id: runId, status: window.admissionStatus, task_url: `/web/tasks/${id}`,
                    status_url: `/web/tasks/${id}/runs/${runId}/status`};
                if (window.deferTask === id) await new Promise(resolve => { window.pendingPosts[id] = resolve; });
                return new Response(JSON.stringify(data));
            }
            if (window.failPoll) return new Response('', {status: 503});
            const runId = Number(String(url).match(/runs\/(\d+)/)[1]);
            const status = window.runStates[runId] || 'running';
            return new Response(JSON.stringify({ok: true, run_id: runId, title: `Run ${runId}`, status,
                terminal: status === 'done', status_label: status, tone: status === 'done' ? 'ok' : 'live',
                outcome_title: `finished ${runId}`, outcome_message: 'confirmed', task_url: `/web/tasks/${id}`,
                html: `<p>run ${runId} ${status}</p>`}));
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
    submit(page, 1)
    assert page.evaluate("calls.filter(c => c.post).length") == 1
    page.evaluate("runStates[10] = 'done'")
    page.clock.run_for(5100)
    submit(page, 1)
    page.wait_for_function("calls.filter(c => c.post).length === 2")
    keys = page.evaluate("calls.filter(c => c.post).map(c => c.key)")
    assert keys[0] != keys[1]


def test_error_actions_live_in_the_footer_and_authorization_is_linked_in_the_body(page):
    page.evaluate("""() => {
            admissionError = {
                ok: false, code: 'reauth_required',
                title: 'Нужно заново подключить доступ к источнику',
                message: 'Сохранённая авторизация истекла, поэтому запуск не начат.',
                hint: 'Сохранённая авторизация истекла. Откройте задачу и обновите подключение источника.',
                auth_url: '/web/settings?tab=connections', auth_label: 'Обновить подключение',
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
    assert footer.get_by_role("button", name="Свернуть").count() == 1

    page.evaluate("admissionError = null")
    footer.get_by_role("button", name="Повторить").click()
    page.wait_for_function("calls.filter(c => c.post).length === 2")
    page.wait_for_function("document.querySelector('[data-task-run-modal-body]').textContent.includes('run 11')")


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
