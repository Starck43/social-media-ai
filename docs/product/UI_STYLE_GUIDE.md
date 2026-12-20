# UI Style Guide & Control System

Shared design conventions for all `/web` pages (`app/static/css/ui.css`, `app/static/css/shell.css`,
`app/web/templates/web/_pickers.html`, `app/web/templates/web/_macros.html`). Every new page or
redesign MUST reuse these classes and patterns instead of introducing one-off buttons, native
`<select>` controls, or custom contrast overrides.

## 1. Button Hierarchy

Keep visual weight restrained — **at most one solid primary button per screen**.

| Class | Purpose | Visual contract |
| --- | --- | --- |
| `.ui-button.ui-button-primary` | Single main CTA on a page (e.g. «Сохранить», «Создать сценарий») | Solid `--ui-accent` fill; white text (`var(--color-surface)`) in light theme, dark slate (`var(--color-slate-950)`) in dark theme. |
| `.ui-button.ui-button-soft` | Repeated positive actions in lists or secondary header CTAs (e.g. «Создать задачу» in list rows) | Calm accent-tinted fill (`--ui-accent-soft` blended with `--color-surface`), subtle accent border, `--ui-accent` text. Never competes with the primary button. |
| `.ui-button` | Standard neutral actions (e.g. «Дублировать», «Действия») | Surface background, `--color-border-strong` outline, `--color-text` label. |
| `.ui-button.ui-button-quiet` | Low-emphasis navigation, cancel, expand, or sidebar toggle icons | Transparent border/background until hover. |
| `.ui-button.ui-button-danger-quiet` | Destructive actions («Удалить») | Muted rose label/icon on transparent surface; tinted rose hover. Always paired with `ui-confirm` (`data-confirm`, `data-confirm-title`, `data-confirm-label`). |

## 2. Compact Status Pills & Filter Pills

- **Read-only status & metadata badges:** use `.task-hub-pill` (`app/static/css/task-list.css`) or `.ui-badge` (`app/static/css/ui.css`) — compact height (`<= 26px`), muted surface tint, optional semantic tone (`task-hub-status--in_progress`, `task-hub-status--cancelled`, `ui-positive`, `ui-neutral`, `ui-negative`).
- **Interactive filter / capability pills:** use `.ui-pill-btn` (`app/static/css/ui.css`), which explicitly enforces `min-height: 28px`, `border-radius: 999px`, `0.75rem` font size, and `aria-pressed="true"` accent-soft active styling (overriding the global `.ui-shell button { min-height: 40px }` rule).
- Never render tall `40px` filter chips for compact toggle bars such as social network filters (`Все сети / ВКонтакте / Telegram / MAX`).

## 3. Custom Listbox (`popover_select`) & Command Menus

- **Single-choice dropdowns:** ALWAYS use the shared `popover_select(...)` macro from `app/web/templates/web/_pickers.html` (`[data-shell-popover][data-popover-select]`), never raw native `<select>` elements in `/web` user-facing forms.
  - Supports keyboard navigation, option hints, and checkmark indicator (`✓`).
  - Matches trigger width (`width: 100%`) and scrolls cleanly up to `320px`.
- **Action / command menus (e.g. «Действия» in list rows):** use `[data-shell-popover]` **without** `data-popover-select`, with `role="menu"` / `role="menuitem"`, `width: max-content; min-width: 13.5rem; right: 0; left: auto; white-space: nowrap;` so labels never break vertically inside narrow trigger columns.
  - Keep command labels concise («Изменить», «Активировать» / «Деактивировать», «Дублировать», «Удалить»).
  - Separate destructive commands with a thin hairline divider (`.scenario-actions-sep`) and attach `data-confirm` on the form.

## 4. Circular Radios, Checkboxes & Progressive Choices

For AI-assisted creation flows and multi-option selection (inspired by Notion / Slack / Coder):

- **Circular check indicator (`.sc-choice-circle`):** `20px` circular ring (`border-radius: 999px`) that fills with `--ui-accent` and a crisp white/dark `✓` when selected. Used consistently for both single-choice radio cards (`.sc-radio-card`) and multi-select option cards (`.sc-check-card`, `.sc-preset-item`).
- **Progressive step collapse:** during creation, vertical radio cards collapse after selection into a compact one-line summary with a `popover_select` chevron trigger so the user can still change the choice before saving. Once saved, immutable fields (such as scenario `task_type`) render as a locked read-only badge (`.sc-readonly-type`).
- **Vertical-line option trees (`.sc-var-tree`):** expandable advanced option lists use a `2px` accent-tinted left border with circular checkboxes and plain Russian titles + hints — never raw `{variable}` template syntax or JSON textareas in end-user views.

## 5. Color-Coded Range Sliders & Semantic Scales

Use interactive visual controls instead of technical enums or raw JSON for numeric thresholds and ordinal levels:

- **Thinking effort (`thinking_effort`):** 3-stop range slider (`.sc-range-slider--effort`) transitioning emerald (`Быстрый`) → cyan (`Сбалансированный`) → violet (`Глубокий`) with clickable stop labels and a live semantic badge (`.sc-tone-badge`).
- **Sentiment (`sentiment.categories`):** color-coded interactive pills (`.sc-tone-chip`) with semantic dots (rose `Негативный`, amber `Нейтральный`, emerald `Позитивный`, violet `Смешанный`).
- **Toxicity sensitivity (`toxicity.level`):** 3-stop range slider (`.sc-range-slider--toxicity`) transitioning emerald (`Чувствительный`) → amber (`Сбалансированный`) → rose (`Только критичная`).
- **Preset + custom inputs:** offer common business choices as circular-check chips paired with a single comma-separated text input for custom entries and compact numeric sliders for limits/confidence thresholds.

## 6. List Density & Destructive Confirmation

- **One description per row:** display a scenario or item description once, always on a new line directly below its title (`.scenario-row-subtitle`, 2-line clamp). Never duplicate the same description inside the expandable details drawer.
- **Confirmation dialogs (the standard):** every destructive or costly action MUST confirm through the shared dialog shell (`app/web/templates/web/_confirm.html` + `app/static/js/ui-confirm.js`, included once from `base.html`) — never native `confirm()`/`alert()` and never one-off inline «Подтвердить / Отмена» bars. Form submits use `data-confirm` (body: what happens, irreversibility), `data-confirm-title` (question) and `data-confirm-label` (accept button). Non-form actions (click/Alpine/fetch handlers, e.g. chat message deletion, history clearing, large-attachment sends) MUST `await uiConfirm({ title, message, label })` — the programmatic promise from the same script, resolving `true` only on explicit acceptance and failing closed (resolves `false`) when the dialog is unavailable or another confirmation is pending. State consequences plainly: what is deleted or spent, what is preserved.

## 7. In-place reauthorization

When a personal connection requires sign-in again, let its owner start the provider flow
in one click beside the affected status, without visiting Settings. Use the same action
on the source page and in its dialog (VK example «Войти в VK заново»). Other members
see who needs to reconnect. Never substitute the viewer's credentials for another owner's.

Keep the original page or dialog, unsaved edits and list filters intact while the provider
handles any required confirmation. Bind the return to the initiating session and OAuth
state. On return, refresh the connection status from the server. Show success only after
verification. On cancellation or failure keep the action available with a short explanation.

Use one service launcher per connector on both desktop and mobile. Pair the icon with
a text alternative. A plus means a new connection, a green check confirms access, and
a refresh action starts renewal when supported. Distinguish unverified credentials
from confirmed connections. Use the shared confirmation in `_source_connect_step.html`
and keep optional account management collapsed. Respect reduced motion.

In Sources, show access beside the name and a count only for linked tasks. Describe
collection and check recency separately. Keep one search sandbox entry. Identify the
network inside and offer a selector when multiple providers support search. Nested
editors retain the parent URL, filters and unsaved inputs.

## Shared component checklist

Read this section and the relevant control section before implementing any web UI.
Check existing templates and styles first. Extend an existing primitive rather than
forking a task-, scenario- or chat-specific copy. Test keyboard operation, narrow and
wide layouts, both themes, disabled/read-only state, and form submission.

- A selectable item has one native input and one visible tick in an accent-filled
  circle, not a dot or a second visible checkbox. Use `switch_toggle` from
  `web/_macros.html` for a standalone on/off setting, with an explicit label.
- Model choices share `web/_model_picker.html` and `model-picker.js`. Show real
  health and modality hints only. When the form owns a separate reasoning control,
  omit the model details pane, not the shared option row.
- A docked panel shares its parent's background and scroll; its divider meets the
  header and extends to the bottom. Only overlays need a separate background.
  Respect reduced motion, keep one heading, and restore focus on close.
- Task-specific chat must stay on the authorized task conversation and reuse the
  embedded chat workspace, never a second global navigation shell.

Component map (load only what the change uses):

- Use shell shape tokens `--ui-radius-card`, `--ui-radius-control` and
  `--ui-radius-badge` for new local wrappers, rather than a second radius scale.
- For connector sidebars, reuse `service_buttons` from
  `web/_empty_services_sidebar.html`; reuse the shared source connection dialog.
  Unknown and unavailable are not offers to connect; saved is not verified.

- `web/_macros.html`: place `choice_check()` immediately after the native
  checkbox/radio inside its label. Do not combine it with `switch_toggle`.
- `web/_pickers.html`: use `popover_select(..., searchable=true)` for a long
  list and `member_picker` for multiple members. Unnamed searches must not be
  submitted or mark a draft dirty. Preserve disabled state and form ownership.
- `web/_icons.html`: register local source/provider marks once in `brand_icon`.
  Pass a localized accessible label; unknown keys keep the readable text.
- `css/ui.css`: share `ui-panel-motion` and `ui-panel-away` on entry and
  exit. Respect native dialog focus, Escape and reduced-motion preferences.
- Use the existing form snapshot for dirty indicators, save-button state and
  unsaved-close confirmation. Include controls docked via the form attribute.
