"""Source-only and template checks for P20-T19 workspace control consistency."""

from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader, StrictUndefined

__source_only__ = True

ROOT = Path(__file__).parents[2]


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _jinja_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(ROOT / "app" / "web" / "templates")),
        undefined=StrictUndefined,
        autoescape=True,
    )
    env.filters["ui_label"] = lambda value: value
    return env


def test_popover_macros_and_shell_runtime_support_work_pickers():
    macros = read("app/web/templates/web/_macros.html")
    pickers = read("app/web/templates/web/_pickers.html")
    shell_js = read("app/static/js/shell.js")

    assert "{% macro work_picker(" in pickers
    assert "{% macro workspace_picker(" in pickers
    assert "{% macro work_picker(" in macros
    assert "shell:popover-mount" in shell_js
    assert "popover.closest('dialog:modal, [role=\"dialog\"]')" in shell_js

    template = _jinja_env().from_string(
        '{% from "web/_macros.html" import work_picker, workspace_picker %}'
        '{{ work_picker("scope", "planner-source-scope", [("all", "Все"), ("selected", "Выбранные")], "all", "Источники", model="sourceScope") }}'
        '{{ workspace_picker("tasks-tenant", [SimpleNamespace(id=7, name="Acme")], 7) }}'
    )
    rendered = template.render(SimpleNamespace=SimpleNamespace)
    assert 'id="planner-source-scope-trigger"' in rendered
    assert 'x-model="sourceScope"' in rendered
    assert 'data-popover-option="7"' in rendered
    assert 'aria-selected="true"' in rendered


def test_chat_composer_alignment_and_reactive_upload():
    chat_html = read("app/web/templates/web/chat.html")
    chat_js = read("app/static/js/chat.js")
    chat_css = read("app/static/css/chat.css")

    assert "work_picker" in chat_html
    assert 'id="chat-connector-device-trigger"' in chat_html or "'chat-connector-device'" in chat_html
    assert "chat-create-task" not in chat_html
    assert "/web/tasks/new?from=chat" not in chat_html
    assert "|| conversationBlocked()" in chat_html
    assert "chat-panel-tab" not in chat_html
    assert 'aria-label="Инструкция агента"' in chat_html
    assert 'class="chat-params-advanced"' in chat_html
    assert "position: static;" in chat_css
    assert '<div class="chat-input-row">' not in chat_html

    composer = chat_html.split('class="chat-composer"', 1)[1].split("</form>", 1)[0]
    above_bar, action_bar = composer.split('<div class="chat-composer-bar">', 1)
    assert above_bar.index("data-chat-quick-actions") < above_bar.index('id="chat-message-input"')
    assert 'x-show="isGeneralChat()"' in above_bar
    assert "{% if not is_embedded %}" in above_bar
    assert "chat-attachment-limits" not in action_bar
    assert "openAttachmentLimits()" not in action_bar
    assert "handleAttachClick()" in action_bar
    assert "stopGeneration() : sendMessage()" in action_bar

    assert "isGeneralChat()" in chat_js
    assert "if (this.isEmbedded)" in chat_js
    assert "const entry = this.attachments[this.attachments.length - 1];" in chat_js
    assert ".chat-composer-bar" in chat_css
    assert ".chat-composer-tools" in chat_css
    assert ".chat-send-stop" in chat_css
    assert ".chat-task-drawer" in chat_css


def test_task_assist_guards_against_nested_frames_and_stalled_promises():
    dialog_js = read("app/static/js/task-editor-dialog.js")
    editor_js = read("app/static/js/task-editor.js")
    quick_create = read("app/web/templates/web/task_quick_create.html")
    task_chat = read("app/web/templates/web/_task_chat.html")
    compose_py = read("app/web/task_compose.py")
    chat_py = read("app/web/chat.py")
    runtime_py = read("app/agent/runtime.py")

    assert 'url.searchParams.get("embedded") !== "1"' in dialog_js
    assert "^\\/(?:web\\/|app\\/)?tasks" not in dialog_js
    assert 'chatUrl.searchParams.get("embedded") !== "1"' in editor_js
    editor_dialog = read("app/web/templates/web/_task_editor_dialog.html")
    assert '{% if not embedded_editor %}<nav aria-label="Разделы задач">' in quick_create
    assert "data-dialog-return-manual" in editor_dialog
    assert "data-return-manual" in quick_create
    assert "Открыть сохранённую задачу" not in quick_create
    assert "task-chat-turn" in task_chat
    assert "/web/chat?conversation=task:{task.id}&embedded=1" in compose_py
    assert "work_task_edit" in chat_py and "title и description" in chat_py
    assert "_human_work_task_edit" in runtime_py
    assert '"work_task_editor_draft"' in runtime_py


def test_inbox_and_task_surfaces_replace_native_selects_and_keep_routes():
    communications = read("app/web/templates/web/communications.html")
    categories = read("app/web/templates/web/_inbox_categories.html")
    task_hub = read("app/web/templates/web/task_hub.html")
    calendar = read("app/web/templates/web/task_calendar.html")

    assert 'class="ui-segment"' in categories
    assert "/web/communications?" in categories
    assert 'href="/web/chat"' in communications
    assert 'href="/web/contacts"' in communications
    assert 'href="/tasks?filter=commitments' in communications
    assert 'href="/knowledge/followups?boundary=' in communications
    assert "<select" not in communications
    assert "'inbox-triage-category'" in communications
    assert "'inbox-channel'" in communications

    assert "<select" not in task_hub
    assert "'task-hub-status'" in task_hub
    assert "'task-hub-priority'" in task_hub
    assert 'action="/web/tasks"' in task_hub

    assert "icon('arrow-left')" in calendar
    assert "icon('arrow')" in calendar


def test_workspace_surface_styles_preserve_contracts_and_theme_tokens():
    work_styles = read("app/static/css/work-redesign.css")
    calendar_styles = read("app/static/css/task-calendar.css")
    task_list_styles = read("app/static/css/task-list.css")

    assert ".chat-panel-tabs" in work_styles
    assert ".work-picker > .ui-button" in work_styles
    assert ".ui-button-primary" in work_styles
    assert ".communications-page [data-inbox-thread-item]" in work_styles
    assert ".task-calendar-day" in calendar_styles
    assert "var(--color-surface)" in calendar_styles
    assert "var(--color-surface-secondary)" in calendar_styles
    assert "var(--color-border)" in calendar_styles
    assert ".task-hub-field" in task_list_styles
    assert 'class="task-hub-row' in read("app/web/templates/web/_task_item_card.html")
    row = task_list_styles.split(".task-hub-row {", 1)[1].split("}", 1)[0]
    assert "border-radius: var(--ui-radius-card)" in row
    assert "background: var(--color-surface)" in row
    assert ".task-hub-row:focus-within" in task_list_styles
