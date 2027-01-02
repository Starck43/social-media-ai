# UI Style Guide & Control System

Canonical design system, CSS layer architecture, and reusable Jinja component
catalog for all `/web` pages. Follow the repository's lazy-reading rule: read
the **Quick Router** below, then jump only to the section and source file your
change touches.

## Quick Router

| If you are touching… | Read section | Canonical files |
| --- | --- | --- |
| Radii, control heights, colors, light/dark parity | [`#css-layers-and-tokens`](#css-layers-and-tokens) | `app/static/css/theme.css`, `app/static/css/ui.css` |
| Shared Jinja macros (chips, disclosures, banners, inputs, pickers, icons) | [`#shared-components`](#shared-components) | `app/web/templates/web/_ui_components.html`, `_macros.html`, `_pickers.html`, `_icons.html` |
| Buttons & CTA hierarchy | [`#1-button-hierarchy`](#1-button-hierarchy) | `app/static/css/ui.css` |
| Status badges, semantic chips, filter pills | [`#2-compact-status-pills--filter-pills`](#2-compact-status-pills--filter-pills) | `app/static/css/ui.css`, `web/_ui_components.html` |
| Dropdowns (`popover_select`) & action menus | [`#3-custom-listbox-popover_select--command-menus`](#3-custom-listbox-popover_select--command-menus) | `app/web/templates/web/_pickers.html`, `app/static/js/shell.js` |
| Circular radios, checkboxes, progressive choice cards | [`#4-circular-radios-checkboxes--progressive-choices`](#4-circular-radios-checkboxes--progressive-choices) | `app/static/css/ui.css`, `web/_macros.html` |
| Model picker & reasoning effort | [`#model-picker-and-agent-controls`](#model-picker-and-agent-controls) | `web/_model_picker.html`, `app/static/css/model-picker.css` |
| List row density & confirmation dialogs | [`#6-list-density--destructive-confirmation`](#6-list-density--destructive-confirmation) | `web/_confirm.html`, `app/static/js/ui-confirm.js` |
| Service connector sidebars, welcome empty states, connect dialog | [`#7-in-place-reauthorization`](#7-in-place-reauthorization) | `app/static/css/ui-connectors.css`, `web/_empty_services_sidebar.html` |
| Docked right sidebars & mobile modal fallback (T-junction dividers) | [`#8-docked-right-sidebar--mobile-modal`](#8-docked-right-sidebar--mobile-modal) | `app/static/css/ui.css`, `web/_ui_components.html`, `web/sources.html`, `web/task_hub_detail.html` |
| Canonical modal dialog chrome & close button | [`#9-canonical-modal-dialog`](#9-canonical-modal-dialog) | `app/static/css/ui.css`, `web/_sources_dialog.html`, `web/_confirm.html` |
| Page-specific CSS or avoiding style drift | [`#page-css-rules-and-anti-duplication`](#page-css-rules-and-anti-duplication) | `app/static/css/<page>.css` |
| Pre-PR verification | [`#shared-component-checklist`](#shared-component-checklist) | Both light & dark themes, desktop & mobile |

## CSS Layers and Tokens

`app/web/templates/web/base.html` loads shared stylesheets in a strict four-layer
order. Pages extending this base inherit the shared layers. Standalone readers load their own stylesheet and must supply fallbacks for any shared geometry tokens they consume:

1. **`app/static/css/theme.css`** — color palette (`--color-bg`, `--color-surface`,
   `--color-surface-secondary`, `--color-text`, `--color-text-secondary`,
   `--color-border`, `--color-border-strong`, semantic `--color-success*`,
   `--color-warning*`, `--color-danger*`), typography (`--cn-mono`), and
   canonical geometry tokens.
2. **`app/static/css/ui.css`** — reusable UI primitives: `.ui-card`, `.ui-button*`,
   `.ui-control`, `.ui-inline-form-row`, `.ui-segments`/`.ui-segment`,
   `.ui-pill-btn`, `.ui-badge`, `.ui-status-chip*`, `.ui-section-banner-head`,
   `.ui-divider-t`, `.ui-surface-subtle`, `.ui-preset-card*`, `.ui-callout*`,
   `.ui-disclosure*`, `.ui-welcome-card*`, `.ui-source-availability-*`,
   `.ui-choice-control` / `.sc-choice-circle`, and dialog/panel motion helpers.
3. **`app/static/css/ui-connectors.css`** — single source of truth for
   `.empty-services-*` right-hand collapsible sidebars, `.source-services` /
   `.source-connector` rows, `.source-service-state` indicators,
   `dialog.source-connect-dialog`, `.source-connect-progress`, and
   `.source-connect-success`. Do **not** duplicate these rules in page CSS
   (including `sources-dialog.css`).
4. **`app/static/css/shell.css`** — navigation rail, sticky header, right drawer,
   and shared popovers.
5. **Page-specific CSS** (`{% block extra_head %}`) — layout and page-unique
   components only; never re-declare global tokens or override `.ui-*` radii.

The public promo shell follows the same theme and shared UI layers without the
private navigation, connector layer or polling. `web/promo/base.html` loads
`theme.css`, `ui.css`, then `promo.css` (presentation and layout only). Its
initial dark fallback does not change a saved light, dark or system preference.

### Canonical Geometry & Surface Tokens

| Token | Value | Use for |
| --- | --- | --- |
| `--ui-radius-card` | `0.75rem` (`12px`) | Cards, modals, panels, drawers, disclosures, segmented containers (`--cn-radius` aliases this token). |
| `--ui-radius-control` | `0.5rem` (`8px`) | Inputs, buttons, selects, tabs, connector rows, inner list tiles (`--cn-radius-sm` aliases this token). |
| `--ui-radius-badge` | `0.375rem` (`6px`) | Status chips, read-only badges, counts, compact tags. |
| `--ui-radius-pill` | `999px` | Filter pills, switches, floating launcher. |
| `--ui-radius-circle` | `50%` | Status dots, circular avatars, circular icons. |
| `--color-input-focus-bg` | Theme-aware tint | Subtle surface shift for focused inputs, textareas, and chat composers in light/dark themes. |
| `--ui-control-height` | `38px` | Desktop single-line `.ui-control`, `.ui-button`, `.ui-inline-form-row` controls (aligned flush in horizontal rows). |
| `--ui-control-height-touch` | `44px` | Mobile touch targets (`@media (max-width: 767px)`). |
| `--ui-accent` / `--ui-accent-soft` | Cyan light/dark pair | Primary CTA fill, active borders, subtle accent surfaces. |

**Light & dark theme parity:** never hardcode dark-only Tailwind colors
(`bg-cyan-950/80`, `bg-slate-900/70`, `border-slate-800`, `text-cyan-300`) in
templates. Use `.ui-status-chip--*`, `.ui-surface-subtle`, `.ui-divider-t`,
`.ui-preset-card`, `.ui-callout--*`, or CSS variables from `theme.css` so both
themes stay legible with zero extra overrides.

## Shared Components

Reuse these templates before creating any new markup:

| File | Exports / Purpose | When to use |
| --- | --- | --- |
| `web/_ui_components.html` | `credit_balance(plan)` | Account settings and model picker. Show settled and reserved AI credits separately. Use the native progress bar only for a known positive limit. |
| `web/_ui_components.html` | `status_chip(label, tone='accent', icon_name=none, title='', extra_class='', data_attrs=none)` | Theme-safe semantic status tags (`accent`, `success`, `warning`, `danger`, `muted`). |
| `web/_ui_components.html` | `circular_chevron(extra_class='')` | Original 28px outlined chevron for collected content and analysis option disclosures. Keep a full-row summary or a transparent `.ui-circular-disclosure` button as the 38/44px target; the glyph is decorative. |
| `web/_ui_components.html` | `disclosure(summary, open=false, data_attrs=none, extra_class='')` (`{% call %}`) | Quiet collapsible secondary options (e.g. boundary filters & source matrix on empty pages). |
| `web/_ui_components.html` | `section_banner(title, subtitle='', badge_label='', badge_tone='accent', extra_class='')` | Standard top card header with title, muted hint, optional status chip, and optional `{% call %}` body. |
| `web/_ui_components.html` | `sidebar_close_button(aria_label='Свернуть панель', title='Свернуть панель', extra_class='', data_attrs=none)` | Responsive right-sidebar collapse/close button: renders `icon('panel-right')` when docked on desktop and switches automatically to `icon('close')` (`×`) when opened inside a modal dialog on narrow screens. |
| `web/_ui_components.html` | `loading_skeleton(variant='list', rows=3, label='Загрузка…', extra_class='')` | Animated shimmer loading skeleton (`list`, `cards`, `form`, `chat`) for async pages, drawers, and modals. |
| `web/_macros.html` | `icon`, `badge`, `control`, `choice_check`, `switch_toggle`, `empty_state_card` | Core inputs, badges, circular checks, switches, and empty-state welcome cards. |
| `web/_pickers.html` | `popover_select`, `member_picker`, `task_assignees_picker` | Every single-choice dropdown (never raw `<select>`), generic multi-member picker, and unified inline task owner + removable co-assignee chips picker. |
| `web/_icons.html` | `brand_icon(key, label)` | Localized provider/source logos (VK, Telegram, MAX, Mail, Yandex Disk, 1C, etc.). |
| `web/_empty_services_sidebar.html` | `services_panel_toggle`, `services_sidebar`, `service_buttons` | Collapsible desktop right sidebar + mobile drawer for connecting services on empty pages. |
| `web/_source_availability.html` | Include (`source_types`, `boundary`, `source_availability_embedded`) | Borderless localized Russian source-type availability matrix (`Доступно` / `Отключено` / `Недоступно` / `Нет доступа`). |
| `web/_evidence_boundary_filter.html` | Include (`boundary`, `boundary_filter_embedded`) | Inline boundary selector (`Облачные` / `Локальные` / `Все`) with aligned `38px` controls. |
| `web/_model_picker.html` | Model + reasoning picker | Shared LLM picker across chat, scenarios, tasks, and settings. |
| `web/_confirm.html` | Shared confirmation dialog | Included once in `base.html`; driven via `data-confirm` or `await uiConfirm(...)`. |

### Bell, outcome toast and async task drawer

The shared bell uses the standard card, filter pills and icon controls. Keep
its modal centered. New task outcome toasts reuse scoped inbox polling and
popup preferences; use the status text plus semantic success, warning or
danger tokens. Cancelled runs stay in the bell without a toast, as does the
complete notification when a toast expires.
`TASK_OUTCOME_TOAST_SECONDS` controls display time; avoid timers inside page
templates. The task editor uses one loading skeleton, centered in the frame
pane until the embedded document loads. Keep intentionally centered variants
centered; only the right drawer slides and its motion respects reduced motion.

## 1. Button Hierarchy

Keep visual weight restrained — **at most one solid primary button per screen**.

| Class | Purpose | Visual contract |
| --- | --- | --- |
| `.ui-button.ui-button-primary` | Single main CTA on a page (e.g. «Сохранить», «Создать сценарий») | Solid `--ui-accent` fill; white text (`var(--color-surface)`) in light theme, dark slate (`var(--color-slate-950)`) in dark theme. |
| `.ui-button.ui-button-soft` | Repeated positive actions in lists or secondary header CTAs (e.g. «Создать задачу» in list rows) | Calm accent-tinted fill (`--ui-accent-soft` blended with `--color-surface`), subtle accent border, `--ui-accent` text. Never competes with the primary button. |
| `.ui-button` | Standard neutral actions (e.g. «Дублировать», «Действия») | Surface background, `--color-border-strong` outline, `--color-text` label. |
| `.ui-button.ui-button-quiet` | Low-emphasis navigation, cancel, expand, or sidebar toggle icons | Transparent border/background until hover. |
| `.ui-sidebar-close` | Closing right-hand docked sidebars and slide-over panels | Medium `20px` `icon('close')` without border/ring, muted secondary color, subtle surface hover (`40px` hit target). |
| `.ui-button.ui-button-danger-quiet` | Destructive actions («Удалить») | Muted rose label/icon on transparent surface; tinted rose hover. Always paired with `ui-confirm` (`data-confirm`, `data-confirm-title`, `data-confirm-label`). |

## 2. Compact Status Pills & Filter Pills

- **Read-only status & metadata badges:** use `.task-hub-pill` (`app/static/css/task-list.css`) or `.ui-badge` (`app/static/css/ui.css`) — compact height (`<= 26px`), muted surface tint, optional semantic tone (`task-hub-status--in_progress`, `task-hub-status--cancelled`, `ui-positive`, `ui-neutral`, `ui-negative`).
- **Chat composer (page drawer and full chat):** use `.ui-button.ui-button-icon.ui-composer-send` with the existing send glyph and an accessible name. It matches the `36px` model-selector height across all viewports. Command buttons inside the page-agent drawer use `--ui-radius-control`. `.ui-composer-input` removes the nested focus outline only inside a composer with a visible `:focus-within` border and `--color-input-focus-bg` surface shift; individual buttons retain keyboard focus indication.
- **Interactive filter / capability pills:** use `.ui-pill-btn` (`app/static/css/ui.css`), which explicitly enforces `min-height: 28px`, `border-radius: 999px`, `0.75rem` font size, and `aria-pressed="true"` accent-soft active styling (overriding the global `.ui-shell button { min-height: 40px }` rule).
- Never render tall `40px` filter chips for compact toggle bars such as social network filters (`Все сети / ВКонтакте / Telegram / MAX`).

## 3. Custom Listbox (`popover_select`) & Command Menus

- **Single-choice dropdowns:** ALWAYS use the shared `popover_select(...)` macro from `app/web/templates/web/_pickers.html` (`[data-shell-popover][data-popover-select]`), never raw native `<select>` elements in `/web` user-facing forms.
  - Supports keyboard navigation, option hints, and checkmark indicator (`✓`).
  - Matches trigger width (`width: 100%`) and scrolls cleanly up to `320px`.
- **Action / command menus (e.g. «Действия» in list rows):** use `[data-shell-popover]` **without** `data-popover-select`, with `role="menu"` / `role="menuitem"`, `width: max-content; min-width: 13.5rem; right: 0; left: auto; white-space: nowrap;` so labels never break vertically inside narrow trigger columns.
  - Keep command labels concise («Изменить», «Активировать» / «Деактивировать», «Дублировать», «Удалить»).
  - Separate destructive commands with a thin hairline divider (`.scenario-actions-sep`) and attach `data-confirm` on the form.

### Model picker and agent controls

Model choices share `web/_model_picker.html` and `model-picker.js`. Show real
health and modality hints only. When the form owns a separate reasoning control,
omit the model details pane, not the shared option row.

## 4. Circular Radios, Checkboxes & Progressive Choices

Use these controls in forms for tasks, collection, and scenario instructions.

- Render the indicator with `choice_check()` immediately after the native input. It has a fixed `20px` outer diameter with a compact `16px` variant inside filter pills, sentiment chips, and preset choices. Both states use the same diameter, line height, padding, and border width.
- For a standalone checkbox beside a separately clickable title, show only the circular indicator. Keep the outer label transparent and borderless in every state, with a 38px hit area (44px on mobile), an accessible input name and visible focus on the circle. See `.cloud-mark` in the folder picker.
- Use `.ui-choice-control` when the checkbox and its text share one clickable label. It uses the control radius and 38/44px minimum height shared by fields and buttons. A selected option changes its border and fill. A secondary button can live beside the checkbox label and fit within the same row height.
- Use `.ui-choice-with-input` when a checkbox enables an adjacent field. Keep the text field outside the checkbox label so each control can receive focus independently. In a list of saved choices, put the row for custom input above the list. Synchronize the field's disabled state with the checkbox so the form includes the field only while selected.
- Use `.ui-control` for text fields. The existing border changes to `--ui-accent` on focus without a width change. The keyboard focus indicator remains visible.
- **Progressive step collapse:** during creation, vertical radio cards collapse after selection into a compact one-line summary with a `popover_select` chevron trigger so the user can still change the choice before saving. Once saved, immutable fields (such as scenario `task_type`) render as a locked read-only badge (`.sc-readonly-type`).
- **Vertical-line option trees (`.sc-var-tree`):** expandable advanced option lists use a `2px` accent-tinted left border with circular checkboxes and plain Russian titles + hints — never raw `{variable}` template syntax or JSON textareas in end-user views.

- Use `.ui-disclosure-chevron` as a decorative circular indicator inside
  the actual disclosure button or summary. The parent owns its accessible
  name, focus ring, expanded state and touch target. Reuse it for task
  methodology choices and raw result sections; its rotation respects
  reduced motion.

### Shared choice examples

```jinja
{% from "web/_macros.html" import choice_check %}

<label class="ui-choice-control">
    <input type="checkbox" name="collection_content_types" value="comments">
    {{ choice_check() }}
    <span>Комментарии</span>
</label>

<div class="ui-choice-control ui-choice-with-input" data-source-address-row>
    <label class="ui-choice-with-input-check">
        <input type="checkbox" aria-label="Добавить источники по ссылке"
               data-source-address-toggle>
        {{ choice_check() }}
    </label>
    <input class="ui-control" type="text" name="usernames" disabled
           aria-label="Имена или ссылки VK и Telegram"
           placeholder="Например, vk.com/club123 или @channel">
</div>

<button class="ui-button ui-button-primary" type="submit">Сохранить</button>
```

The source picker implements the checkbox binding in `app/static/js/task-editor-dialog.js`.
The source choices and analysis directions use the same shared control styles in
`web/_social_fields.html` and `web/_task_methodology_sidebar.html`.

## 5. Color-Coded Range Sliders & Semantic Scales

Use interactive visual controls instead of technical enums or raw JSON for numeric thresholds and ordinal levels:

- **Thinking effort (`thinking_effort`):** 3-stop range slider (`.sc-range-slider--effort`) transitioning emerald (`Быстрый`) → cyan (`Сбалансированный`) → violet (`Глубокий`) with clickable stop labels and a live semantic badge (`.sc-tone-badge`).
- **Sentiment (`sentiment.categories`):** color-coded interactive pills (`.sc-tone-chip`) with semantic dots (rose `Негативный`, amber `Нейтральный`, emerald `Позитивный`, violet `Смешанный`).
- **Toxicity sensitivity (`toxicity.level`):** 3-stop range slider (`.sc-range-slider--toxicity`) transitioning emerald (`Чувствительный`) → amber (`Сбалансированный`) → rose (`Только критичная`).
- **Preset + custom inputs:** offer common business choices as circular-check chips paired with a single comma-separated text input for custom entries and compact numeric sliders for limits/confidence thresholds.

## 6. List Density & Destructive Confirmation

- **One description per row:** display a scenario or item description once, always on a new line directly below its title (`.scenario-row-subtitle`, 2-line clamp). Never duplicate the same description inside the expandable details drawer.
- **Confirmation dialogs (the standard):** every destructive or costly action MUST confirm through the shared dialog shell (`app/web/templates/web/_confirm.html` + `app/static/js/ui-confirm.js`, included once from `base.html`) — never native `confirm()`/`alert()` and never one-off inline «Подтвердить / Отмена» bars. Form submits use `data-confirm` (body: what happens, irreversibility), `data-confirm-title` (question) and `data-confirm-label` (accept button). Non-form actions (click/Alpine/fetch handlers, e.g. chat message deletion, history clearing, large-attachment sends) MUST `await uiConfirm({ title, message, label })` — the programmatic promise from the same script, resolving `true` only on explicit acceptance and failing closed (resolves `false`) when the dialog is unavailable or another confirmation is pending. State consequences plainly: what is deleted or spent, what is preserved.
- **Task results wording & quiet actions:** keep result purging distinct from scenario deletion — label the summary purge «Очистить результаты» (preserves the scenario and task settings; confirmation explains deletion scope), title the analysis section «Результаты анализа» (no redundant helper paragraphs under the heading), and label raw-evidence drawers «Смотреть собранный контент». Compact row icon actions (`copy`, `download`, `delete`) stay `32×32` on desktop without unfocused borders. On coarse pointers or at widths up to `767px`, use `--ui-control-height-touch` for their minimum width and height and the minimum height of the summary purge button. Override `.ui-shell button[aria-label]` specificity (`ui.css`) and supply a local `.sr-only` rule so labels never leak when Tailwind is unavailable.

## 7. In-place reauthorization

Connected folders use a nested list (`.drive-tree > .drive-branch` in `ui-connectors.css`).
Keep the folder icon and isolated name in `.drive-node-name`, status or access picker next,
and labelled quick actions in `.drive-node-actions`, all inside `.drive-node`.
Use the shared disclosure for structural branches. Never imply a grant on a common parent,
enumerate files on dialog open, or infer a local path from a device folder name.
Keep service disconnect last and confirm destructive actions with the shared dialog.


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

In Settings, show service disconnect with a scope-specific confirmation outside
optional management. Saved connector rows use `.connector-compact-row` and
`connector_menu()` from `web/_connector_actions.html`: keep the current access
visible and one quiet vertical-ellipsis command trigger at all widths. Truncate
long names with an ellipsis but retain the full name in the menu; use the
accessible permission submenu for changing an existing grant. Keep menu
actions scoped to the displayed record, place long menus inside the dialog,
and retain confirmations on write permission and revocation. A healthy
calendar does not offer reauthentication; its sync action belongs to that
calendar, not the provider header. Mail connectors share one verified service
status (one green check) and neutral-weight mailbox rows. Show the actual
application mode (headers only), or the pending/error state, beside each mailbox.
Put scoped recovery, editing and confirmed revocation in the row menu. Do not
offer a synthetic permission switch for a fixed mail transport. The add-mailbox
action is `Добавить ящик`, with provider sign-in indicated as a tooltip; a
single-slot Gmail API connection only offers recovery or removal once saved.
The empty local-device connection uses a
centered folder glyph, one short explanation and a single accent action
(`Настроить папки`); populated rows use the same folder tree, visible
`Только чтение` status and command menu as cloud folders. Do not load or
launch file search in Settings. The system folder chooser and browser
permission prompt cannot be replaced by custom dialogs; request read only,
and restore an app grant without another prompt if read is already granted.
Use the shared confirmation to revoke or forget an app grant. Grant-selected
scans must recheck their opaque, generation-specific ref; separate manual
folder picks are not implicitly revoked by Settings. Use `web/_cloud_folders.html` for private folder
selection and browsing. These pages reuse the shared style tokens and a
nonce-bound script without loading shell polling or storing folder choices.

In Sources, show access beside the name and a count only for linked tasks. Describe
collection and check recency separately. Keep one search sandbox entry. Identify the
network inside and offer a selector when multiple providers support search. Nested
editors retain the parent URL, filters and unsaved inputs.

## 8. Docked Right Sidebar ↔ Mobile Modal

Reference implementations: `app/web/templates/web/sources.html` (`#source-sandbox-layer`)
and `app/web/templates/web/task_hub_detail.html` (`#task-type-sidebar`, `#task-methodology-sidebar`,
`#task-notes`). Every page that opens a contextual right-hand workspace panel MUST follow this pattern:

- **Desktop (`>= 64rem` / `1024px`) — docked right sidebar with T-junction dividers:**
  - The workspace grid (`.has-open-sidebar`) paints a top horizontal divider
    (`border-top: 1px solid var(--color-border)`) directly under the page header,
    intersecting the right sidebar's vertical divider
    (`border-left: 1px solid var(--color-border)`) in a clean T-junction.
  - The docked sidebar shares the page background (`background: transparent`) and
    never wraps itself in a floating card box.
  - The sidebar header (`.task-methodology-head` / `.today-sidebar-head` /
    `.scenario-usage-heading` / `.chat-panel-heading`) contains one `<h2>` title on
    the left, `sidebar_close_button(...)` from `web/_ui_components.html` on the right
    (showing `icon('panel-right')`), and a `border-bottom: 1px solid var(--color-border)`
    divider directly below.
  - Independent scrollports inside docked panels reserve right padding
    (`padding-inline-end: .75rem; scrollbar-gutter: stable;`) so the scrollbar never
    overlaps inputs or buttons, and bottom clearance above the floating chat launcher.
- **Narrow & mobile screens (`< 64rem`) — native modal dialog with `×` close:**
  - The same `<dialog class="task-instructions-layer">` opens via `dialog.showModal()`
    on `var(--color-surface)` instead of docking beside the main column.
  - Inside `dialog:modal`, `sidebar_close_button(...)` automatically switches from
    `icon('panel-right')` to `icon('close')` (`×`) via `ui.css` — never hardcode a
    separate close icon per viewport.
  - Closing via the button or `Escape` restores focus to the opener button and respects
    `prefers-reduced-motion` (`ui-panel-motion` / `ui-panel-away`).

## 9. Canonical Modal Dialog

Reference template: `app/web/templates/web/_sources_dialog.html` (`dialog.shell-dialog`).
Every centered or utility modal dialog across `/web` (`#sources-dialog`,
`#source-detail-dialog`, `#source-connect-dialog`, `#invite-dialog`, `#ui-confirm`,
`.task-workspace-dialog`, `.task-run-modal`, etc.) MUST use this common chrome:

- **Surface & backdrop:** `border: 1px solid var(--color-border)`,
  `border-radius: var(--ui-radius-card)`, `background: var(--color-surface)`,
  `color: var(--color-text)`, and `::backdrop { background: var(--color-backdrop); }`.
- **Header (`.shell-dialog-heading`):** flexbox row with title (`<h2>` / `<h3>`,
  optional status badge beside it) on the left, `button.ui-sidebar-close` with
  `{{ icon('close') }}` (`×`) on the right (never raw text `×` or `.shell-icon-button`),
  and a horizontal `border-bottom: 1px solid var(--color-border)` separator below.
- **Body & scroll:** the outer `<dialog>` is a flex column (`overflow: hidden`) so
  only the inner body scrolls cleanly without double scrollbars; forms inside modals
  use `popover_select`, `.ui-choice-control` + `choice_check()`, and border-only focus.
- **Settings connector tiles:** every full tile opens the same compact (34rem max) connection dialog.
  Do not expand forms in the grid. The dialog uses one readable column, content-width
  action buttons, a primary supported sign-in path, and secondary management on demand.
  Return to the named provider on Settings and reread authorized server state; a
  closed popup, a saved password, or an expired access token is not confirmation.
- **Personal avatar:** the entire portrait is a button. The round plus or pencil
  badge is centered on the top-right corner of the portrait, without dimming or
  obscuring the portrait; its protruding part remains clickable. Keep the square
  preview above a single file chooser; use contain (never crop a logo) and show
  transparency inside the preview only. Keep the neutral initials action and
  outlined Save in the footer. Show only a server-validated preview; choosing a
  file does not update the account.
- **External sign-in profiles:** linked status is noninteractive success text;
  the connect action is an underlined link-style submit button, retaining the
  existing POST, CSRF and provider flow.
- **Slide-over task card drawer (`dialog.task-editor-dialog:not(.task-editor-dialog--centered)`):**
  keeps the right-to-left slide transition and left-arrow (`←`) close button in its
  header without a second divider inside the embedded iframe.

## Page CSS Rules and Anti-Duplication

When editing or adding a page stylesheet (`app/static/css/<page>.css`):

1. **No section overrides on shared primitives:** never re-style `.ui-button`,
   `.ui-control`, `.ui-segment`, or `.ui-card` radii/heights under
   `body[data-shell-section="..."]`.
2. **Use radius tokens, not magic numbers:** replace raw card/control/badge
   radii (`6px`, `8px`, `12px`, `14px`, `.65rem`, `.7rem`, `.85rem`,
   `--cn-radius*`) with `var(--ui-radius-card)`, `var(--ui-radius-control)`, or
   `var(--ui-radius-badge)`. Reserve `999px`/`50%` strictly for true pills and
   circular avatars/checks.
3. **Keep connector styles in `ui-connectors.css`:** never copy
   `.source-services`, `.source-connector`, `.source-connect-dialog`,
   `.source-connect-progress`, or `.source-connect-success` into page CSS.
4. **Align inline form rows:** wrap horizontal `input`/`popover_select` + submit
   button rows in `.ui-inline-form-row` so controls share the exact
   `--ui-control-height` (`38px` desktop, `44px` mobile).
5. **No hardcoded dark-only colors in Jinja templates:** prefer `status_chip`,
   `.ui-surface-subtle`, `.ui-divider-t`, `.ui-preset-card`, and `.ui-callout--*`
   from `ui.css` + `_ui_components.html`.
6. **Modal backdrops use `--color-backdrop`:** never use
   `color-mix(..., var(--color-text) ...)` for `dialog::backdrop` (it turns
   light gray in dark theme).
7. **Keep focus/hover padding on quiet text-icon buttons:** never strip
   `padding-inline: 0` on buttons that paint a background on `:hover`,
   `:focus-visible`, or `[aria-expanded="true"]` (keep at least `.5rem`
   horizontal padding so highlighted text never touches the box edge).
8. **Compact mobile presets & borderless choice rows:** on `<= 639px`, keep
   secondary preset chips (e.g. schedule presets) compact (`min-height: 32px`,
   `font-size: .75rem`, tight padding) rather than full `44px` control height;
   in multi-row source/checkbox lists avoid double borders (no bordered outer
   wrapper around a bordered `<input>`), keep uniform row height and aligned
   checkbox columns, and size mobile `.sc-choice-circle` checks to `1rem` (`16px`).
   When a card header has two compact action buttons on mobile, stack them
   vertically right-aligned beside the wrapping title to avoid a tall extra row.

## Shared component checklist

Read this section and the relevant control section before implementing any web UI.
Check existing templates and styles first. Extend an existing primitive rather than
forking a task-, scenario- or chat-specific copy. Test keyboard operation, narrow and
wide layouts, both themes, disabled/read-only state, and form submission.

- A selectable item has one native input and one visible tick in an accent-filled
  circle, not a dot or a second visible checkbox. Use `switch_toggle` from
  `web/_macros.html` for a standalone on/off setting, with an explicit label.
- Check that selecting an option or revealing its secondary button leaves the
  indicator and row height stable. For a checkbox with a text field, check each
  tab stop, accent border on field focus, and omission of disabled input from submission.
- A docked panel shares its parent's background and scroll; its divider meets the
  header and extends to the bottom. Only overlays need a separate background.
  Respect reduced motion, keep one heading, and restore focus on close.
- Task card context starts closed and belongs to the current tab. An explicit
  opener reveals data already authorized for that card; do not copy the main
  pane into a sidebar or give empty tabs an opener. Use the docked pane when
  it fits and a native modal on narrow viewports, restoring focus on dismissal.
  In an embedded task card put the opener beside the tabs when the page
  header is hidden.
- Task-specific chat must stay on the authorized task conversation and reuse the
  embedded chat workspace, never a second global navigation shell. Let the active
  tab fill the panel below the task tabs; size by remaining space, not a
  viewport-height estimate. The iframe and transcript are transparent with no
  outer frame; history owns scrolling. Keep the styled composer outside the
  scrollport and hide the redundant global launcher while this tab is active,
  reserving only mobile navigation and safe-area clearance. If a fixed live-run footer
  makes the remaining space too short, allow the card to scroll to the
  composer without hiding the run status.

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
- `dialog.task-editor-dialog` (`task-editor.css` + `task-editor-dialog.js`):
  shared right-to-left slide-over transition on open and left-to-right exit on
  «Назад» / `×` / Escape / `task-editor-close` across mobile and desktop,
  disabled under `prefers-reduced-motion`; centered variants stay static.
- Use the existing form snapshot for dirty indicators, save-button state and
  unsaved-close confirmation. Include controls docked via the form attribute.
