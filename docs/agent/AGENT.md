# Agent runtime

Персональный AI-агент в личном чате мессенджера (Telegram/MAX): инструменты,
диалог с памятью, подтверждения опасных операций.

## Как это работает

```
messenger message
  -> app/channels/listener.py        poll (long polling), per-channel
  -> app/agent/runtime.py            handle_inbound()
      1. resolve_inbound: chat -> tenant (bound chat / invite code / owner)
      2. tenant_scope(tenant_id): все менеджеры фильтруют по workspace
      3. active membership + bound User + chat -> RuntimeIdentity (deny if invalid)
      4. permission_scope(User): matching session -> LLM/tools; fresh rights per dispatch
      5. actor-bound confirmation -> fresh identity/right -> one-use tool approval
      6. ответ отправляется обратно в тот же чат
```

## Модули

| Модуль | Роль |
|---|---|
| `app/agent/runtime.py` | Шагающий цикл агента: сессия, лимиты, подтверждения, loop, сборка системного промпта (`build_system_prompt`) |
| `app/agent/prompts.py` | Системный промпт + текст `/help`; `render_style_block` (tenants.agent_style) |
| `app/agent/learning.py` | `run_learn` (факты из чата, watermark), `run_reflect` (гигиена памяти) |
| `app/agent/session.py` | Загрузка/нормализация истории для LLM |
| `app/agent/tools.py` | Реестр, схемы, проверка объявленного права и одноразового подтверждения |
| `app/agent/identity.py` | Активная identity в разрешённом tenant; загрузка User/roles/permissions, повторная проверка |
| `app/agent/confirmation.py` | Привязанные к actor/session intents и одноразовый in-process approval |
| `app/agent/toolset/` | Реализации тулов: `work_tasks`, `planner`, `documents`, `document_entries`, `document_convert`, `document_merge`, `communications`, `llm`, `onec`, `social_brief`, `web_research`, `system`, `collect`, `sources`, `tasks`, `reports`, `actions`, `scenarios` |
| `app/models/agent_session.py` | Одна строка на (tenant, channel, chat_id); volatile `state` |
| `app/models/agent_message.py` | Транскрипт диалога (user/assistant/tool) + токены/стоимость |
| `app/models/agent_feedback.py` | Оценки `/good`,`/bad` (vote, note, сообщение-основание) |
| `app/models/agent_memory.py` | Факты в постоянной памяти: (tenant, scope, key) -> value + provenance |

## Инструменты

Все инструменты зарегистрированы в `TOOL_REGISTRY` в `app/agent/tools.py`
(импорт `toolset` срабатывает по побочному эффекту). Схемы уходят в LLM как
OpenAI function calling.

### Canonical work tasks (`work_task_*`, P22-T07 / P22-T65)

The tools mirror `/api/v2/tasks` and the `worktasks` CLI one-to-one; the
parity test fails when a surface gains an operation the others lack. Reads:
`work_task_sources`, `work_task_list`, `work_task_get`, `work_task_plan_get`,
`work_task_revisions`, `work_task_runs`, `work_task_results`, `work_task_read_results`,
`work_task_run_window`, `work_task_actions`, `work_task_delete_preview`,
`work_task_preview`, `work_task_close_preview`, `work_task_reopen_preview`,
`work_task_decision_preview`, `work_task_resolve_legacy`. Confirmed writes: `work_task_create`, `work_task_edit`
(full `UpdateTask` + `TaskReschedule` fields), `work_task_editor_draft`,
`work_task_publish` (`ExecutionPlan` v1; optional `launch_request_key`
saves and immediately launches in one confirmed action), `work_task_sync_scenario`,
`work_task_rollback_revision`, `work_task_pause`, `work_task_schedule`,
`work_task_complete`, `work_task_close`, `work_task_reopen`, `work_task_delete`,
`work_task_delete_results`, `work_task_run`, `work_task_cancel_run`, `work_task_decide`.
Each is gated on `planner.task.view|create|update|delete` (and `aianalytics` /
`collecteditem` permissions for result deletion) and passes one-use confirmation for
the writes, exactly like `planner_create`.

They return the service projection, not a copy: `actions` carries
`work_status`, `latest_run`, `next_due_at`, the available action references and
the actor-specific pending decisions; `work_task_read_results` exposes bounded,
JSON-safe conclusions, `post_evidence`, `collected_posts` and digests so the chat
agent can run follow-up custom analysis on collected posts without touching raw
ORM models. A refusal becomes `{"error", "code"}` (`work_task_unavailable`,
`work_task_denied`, `work_task_stale`, `work_task_invalid_request`) instead of a raw
exception. `work_task_run` requires `request_key`: the same key and revision replays
the first receipt, a different revision under that key is refused. `work_task_publish`
with `launch_request_key` saves one plan revision and admits its manual run in one
transaction under one confirmation: that gate names payment when the plan uses the
owner's account, saving and immediate launch; a replay with the same actor, key,
expected version and plan returns the same plan revision and run receipt, while any
mismatch is refused without creating another revision, run or job. Omitting the key
keeps publication-only behaviour, and enabling a schedule remains `work_task_schedule`.
For social media
posts exceeding `MAX_MEDIA_SAMPLE_URLS` (6), single-post sampled coverage issues an
`AnalyzedContentReceipt` once all sampled URLs succeed and records `media_sampled`,
`media_urls_analyzed` and `media_urls_total` metadata instead of repeating analysis on
every run ([P22-T65 audit](../audit/p22/p22-t65.md), superseding archived
[P8-T57](../archive/tasks/p8-t57.md)).


### Permission gates (integrated foundation, PR #22)

Runtime допускает только активного участника с привязанным активным User и
согласованными tenant/channel/chat. Роли и права загружаются явно; authority
повторно читается перед инструментами. Весь turn находится в permission_scope.
Owner в runtime — только явная membership-роль SUPERUSER, не NULL и не env-флаг.
Owner override ограничен source/agenttask/agentscenario; глобальные права не даёт.

Both registry paths (`call_tool`/`execute`) recheck the current actor's catalog
permission before invoking a handler. Registration rejects missing, unknown or
alias permissions; there is no PUBLIC/None policy. Names are unique, bounded
identifiers. `TOOL_REGISTRY` is a read-only mapping of frozen specs; parameters
and provider schemas are defensive copies. Raw manager writes remain outside
this registry boundary and still need their own authorization review.
Trusted service/operator scopes do not replace interactive identity.
`confirm=True` still requires the exact one-use, argument/actor/tenant-bound
approval even for a direct registry call with permissions.

`app/agent/tool_contracts.py` derives strict Pydantic input/result adapters from
handler annotations and checks the declared JSON schema at registration. The
supported vocabulary is object/properties/required/additionalProperties (boolean),
array/items, primitive/nullable types, enum, numeric bounds, string pattern and
metadata (title/description/default); unsupported keywords fail registration.
Top-level unknown arguments, coercions (including bool-as-int), missing required
fields and schema violations fail before confirmation consumption and handler
execution. Nested unstructured JSON objects remain use-case validated. Inputs
are copied without coercion/default insertion, preserving confirmation digests.
Results retain their annotated container contract (existing dict[Any] payloads
are not newly claimed to have field-by-field DTO validation) and must be finite
JSON values. Python-only tuples and non-string object keys are rejected at every
depth, including nested `Any` payloads; serialization must not silently normalize
what the handler receives. `call_tool` preserves raising/error-dict semantics;
`execute` returns fixed, payload-free contract/permission/failure messages.

Every declaration has a `ToolBudget`: defaults are 64 KiB arguments, 1 MiB result
and a 120-second cooperative async timeout. A tool may explicitly override these
positive finite limits at registration. JSON byte counts use UTF-8. A timeout or
invalid/oversize result is a failure, not a rollback or proof that no external
effect occurred; never automatically replay a consumed confirmation. The timeout
cannot preempt blocking synchronous work or an adapter suppressing cancellation.
Metadata logging emits only the registered name and a fixed outcome, never
arguments, prompts, credentials, results or exception bodies.

Provider wire serialization lives in `app/services/llm_tool_serialization.py`;
legacy helpers in `tools.py` delegate there so existing runtime/history callers
remain compatible. Registration does not change advertised built-in schemas or
add a new public API/version. Revert this scoped change together (contracts,
registry, serializer and associated tests) to roll back; no DB
migration or persisted confirmation-format change is involved.

### Confirmation flow

1. Fresh identity/right + `confirm=True` create a version-2 intent with a unique intent ID,
   actor/tenant/membership, session, role IDs, current tool contract/schema,
   arguments and expiry (one hour).
2. Runtime returns a preview and does not execute further effects in that batch.
3. The same actor answers yes/no; another actor cannot consume, replace or cancel
   the intent, including through `/stop`.
4. On yes, identity/right/contract/args/session are rechecked. The pending intent
   is consumed through `AgentSessionManager.consume_pending_confirmation`: locked
   fresh state must match the exact observed snapshot in the active tenant-scoped
   session. Removal preserves unrelated keys and returns only after its owned
   transaction commits. A concurrent loser, replacement or commit uncertainty
   never grants dispatch. Identity and permissions are refreshed again immediately
   before the registry consumes the one-use in-process approval and invokes the
   handler. Revocation, change or expiry refuses execution; stale cleanup cannot
   erase a replacement.
5. Legacy version-1 intents, missing bindings or missing unique intent IDs are
   refused: request the action again. Older runtimes reject version 2 rather than
   authorizing an action without atomic consumption.

The integrated compare-and-consume boundary (PR #105) admits at most one handler
invocation for the same stored intent across cooperating processes. Owner-local
bounded acceptance is attributed in [implementation status](../archive/IMPLEMENTATION_STATUS.md);
this documentation audit does not rerun or broaden that evidence. This is not an external-effect transaction fence
or exactly-once delivery guarantee. A crash after consumption can leave an action
unexecuted, and an uncertain commit is not automatically replayed. Privileged
full-state replacement must not resurrect a consumed intent.
Revoke→restore has no epoch. Shared-session policy, durable action receipts and
external-effect recovery require a separate contract.
Use a coordinated runtime upgrade before acceptance: older workers can still
discard newer intents on rejection, and their legacy-only flows are not covered
by this boundary. This package neither deploys nor authorizes a rollout.

`actions_log` и `action_send` требуют `botaction.view`. Последний — только
подтверждаемый локальный preview с literal `dry_run=True`: состояние PENDING,
без approval/result/attempt writes и без отправки. Live request отклоняется.
Другие publication paths этим пакетом глобально не перепроектированы.

Atomic-consumption verification and its historical limitations belong to
[PR #105](https://github.com/Starck43/social-media-ai/pull/105), not the older
PR #22 preparation status. Use that PR and the implementation index for the
exact tested revision and evidence attribution; constraints are in
[TENANCY](../platform/TENANCY.md) and [business readiness](../product/BUSINESS_PRODUCTION_READINESS.md).
PR #22 is integrated, while full durable approval lifecycle work remains open.

### LLM модели и провайдеры

Инструменты в `app/agent/toolset/llm.py` (permission prefix `llmmodel.*`,
`llmprovider.*`):

| Tool | Назначение | Confirm | Право |
|---|---|---|---|
| `llm_providers_list` | список провайдеров (id, name, api_format, base_url, is_active) | нет | `llmprovider.view` |
| `llm_models_list` | список моделей с фильтрами provider_id, model_type, active_only | нет | `llmmodel.view` |
| `llm_model_test` | тест модели (промпт → ответ, usage, нет секретов) | нет | `llmmodel.view` |
| `llm_model_add` | создать модель (provider_id, name, api_model_id, model_type, costs, is_default) | да | `llmmodel.create` |
| `llm_model_update` | частичное обновление модели | да | `llmmodel.update` |
| `llm_model_delete` | удалить модель с preview перераспределения default (dry_run=true по умолчанию) | да | `llmmodel.delete` |

Удаление модели (`llm_model_delete`) показывает план перед выполнением:
- какая модель удаляется
- был ли она default для своего `model_type`
- сколько сценариев (`AgentScenario.text_llm_model_id` / `image_llm_model_id` / `video_llm_model_id`) сбросится в NULL
- кто станет новым default (по приоритету: `last_success_at` → имя в `ai_analytics.llm_model` → любой активный)
- предупреждение, если модели этого типа не останется

### Команды чата

- `/help` — список возможностей
- `/stop` — очистить историю (session остаётся)
- `/good` — отметить последний ответ как удачный (в `agent_feedback`)
- `/bad <заметка>` — жалоба на последний ответ; заметки копятся для рефлексии
- `/memory clear` — стереть выученные факты (только владелец; watermark `learn` остаётся)

## Память и обучение

`memory_set`/`memory_get` — durable KV, скоуп на workspace
(см. `agent_memory_manager`). Теперь память **подмешивается в системный промпт**
автоматически: `build_system_prompt()` (`app/agent/runtime.py`) добавляет
соглашение о стиле (`tenants.agent_style`) и top-N фактов по `confidence`
(`agent_memory.snapshot()`, scope `meta` исключён).

Каждый факт несёт provenance: `source` (`manual`|`learn`|`reflect`),
`confidence` (0.1–1.0), `evidence_message_id` (сообщение-основание, FK SET NULL).

Обучение — два фоновых jobs (см. `docs/agent/AGENT_TASKS_QUEUE.md`):

- `learn` (`app/agent/learning.py::run_learn`) — вытаскивает
  устойчивые факты/предпочтения из новых реплик чата. Watermark в
  `agent_memory(scope=meta,key=learn_msg_wm)`: LLM дёргается только когда
  накопилось `min_messages` (default 8) новых user-реплик — иначе дешёвый skip.
- `reflect` (`run_reflect`) — еженедельная гигиена: сливает
  дубли, чистит устаревшее, понижает `confidence` спорного; из `/bad`-заметок
  готовит **предложение** правки промптов (`prompt_advice`) — применяется
  вручную, автоматической точки правки нет.

Дефолтные cron для обоих заданы в `app/tasks/bootstrap.py`
(`DEFAULT_TASKS`) — там и смотреть актуальные значения.

Промпты агента живут в `AgentScenario`:
`base_prompt` (основная инструкция) + `media_overrides` (JSON: `image`/`video`/`audio` для мультимедиа) + `summary_prompt` (сводка).
Правка — через чат (`scenario_*`), `PUT /api/v1/ai/scenarios/{id}`, веб-мастер
(`/app/scenarios/new`) или админку (`AgentScenarioAdmin`); изменение
подхватывается со следующего запуска задачи (сценарий читается на каждый
run). Автоматическая эволюция промптов **не происходит**: `prompt_advice` из
`reflect` владелец применяет сам.

## Сценарии в чате

Инструменты в `app/agent/toolset/scenarios.py` (см. `docs/agent/AI_PIPELINE_AND_PROMPTS.md`):

| Tool | Назначение | Confirm |
|---|---|---|
| `scenario_list` / `scenario_get` | список и полная карточка сценария | нет |
| `scenario_templates` | готовые пресеты (`app/services/ai/scenario_templates.py`) | нет |
| `scenario_suggest_prompt` | описание задачи → `base_prompt` через LLM | нет |
| `scenario_validate_prompt` | неизвестные переменные в промпте | нет |
| `scenario_create` | из пресета или с нуля | да |
| `scenario_update` | частичное обновление, `scope` сливается по типам | да |
| `scenario_clone` | копия под новым именем (без флага default) | да |
| `scenario_delete` | удаление; возвращает число задач, оставшихся без сценария | да |

Подтверждение — общее для всех write-tools: runtime кладёт вызов в
`session.state['pending_confirmation']` и ждёт «да».

### Web chat

Main and task chats share the same per-attempt limit. The runtime rebuilds a private checkpoint from the authorized transcript on each read. Up to eight earlier user/assistant excerpts precede the recent turns. This lossy summary is untrusted history and is never saved as a message or used for authorization. Pending confirmations stay in session state. Each provider attempt fits the original request to the smaller of the configured ceiling and the known model window. It retains the current user turn with all its tool rounds or stops before dispatch. Transcript paging is independent.

P22 adds a global entry at `/chat` and private task conversations for user delegation and setup assistance on open tasks. The right sidebar selects the session rendered on the main page. Reuse `agent_sessions` and `agent_messages.session_id`; resolve the authorized user/workspace/session before loading history, pending confirmation or model context. [Task chat contract](../product/UNIVERSAL_TASKS.md#task-conversations)
The progressive task editor hands unfinished settings to the same conversation. `work_task_get` returns the actor's `editor_draft`; `work_task_editor_draft` saves those settings without publishing or restoring payment consent. Core fields use `work_task_edit` and the current version. Publication uses preview/publish.
An explicit request to run analysis needs no special payment wording or separate
price warning. Preserve the user's spending restrictions and the standard action
confirmation. Check recent runs before a repeat. A status question triggers a
read only. For an unchanged published plan, read the current revision and use
`work_task_run` with `expected_revision` for a requested new launch.
For a new or revised paid plan with an immediate launch, the task chat prepares
`pay_with_own_account=true`, previews, and calls `work_task_publish` with
`launch_request_key` so one standard confirmation covers payment, saving and launch; no
separate prose payment ask or `work_task_run` follows. Always reuse the task ID supplied by
the conversation; report saved only after a successful tool result.


`/app/chat` использует тот же runtime (`handle_web_message`), что и Telegram/MAX.
Workspace разрешается `TenantUIMiddleware` из `tenant_users` web membership.
Роль передаётся как `role_id` в `handle_web_message()`, permission checks
работают через `permission_scope()` так же, как в messenger.

Сессия агента — одна на (tenant, channel, chat_id): один и тот же web-пользователь
в двух workspaces ведёт два разных диалога, а не общий транскрипт.

Контекст из evidence drawer приходит как `context_type`, `context_id` и
`boundary`, но эти параметры служат только селекторами. Сервер разрешает
сохранённую запись заново в текущем workspace с актуальным ACL; заголовок,
ссылка и граница берутся из сохранённой записи, а подмена выбора в POST
отклоняется. Сейчас в `handle_web_message` передаётся только `cloud`-контекст.
`company`/`local_only` можно просмотреть, но отправка блокируется до runtime
(403): сквозного локального/корпоративного маршрута пока нет. Обычный полный
GET `/app/chat` без контекста сбрасывает закреплённый выбор. См. [P12-T11
acceptance](../audit/p12/p12-t11.md).

### Photo and document attachments (P8-T44)

The web chat accepts private photo and supported document attachments; this does
not imply upload support in Telegram/MAX. Staging, read and deletion are scoped
to the current workspace and user, and staged files are cleaned up after the
turn or cancellation. Image turns require the selected model's image capability
and tier eligibility. Large/high-token attachments require explicit confirmation
before model spend. Extracted file content remains untrusted input and is handled
with prompt-injection safeguards. See the [web-chat routes](../platform/API.md#web-chat-attachments-p8-t44)
and [P8-T44 acceptance](../audit/p8/p8-t44.md) for route and file-validation details.

### Telegram/MAX users

Для telegram/MAX users User разрешается через `tenant_users` → `user_id` → `User`.
Missing `user_id`, inactive/unbound User, inactive membership/workspace or a
missing active chat binding denies runtime access. `has_permission(None, ...)`
is false outside an explicit trusted bypass. A NULL membership role grants no
workspace rights and is not ownership; resolver/env owner flags cannot substitute
for the fresh RuntimeIdentity (PR #22 and later tenancy follow-ups).

## Задачи в чате

Инструменты в `app/agent/toolset/tasks.py`:

| Tool | Назначение | Confirm |
|---|---|---|
| `task_list` | список всех cron-задач с активностью и следующим запуском | нет |
| `task_add` | создать задачу: cron, job_type, sources, selection (tracked_users, keywords_list + keywords_match, topics_list) и run-переменные (brands, competitors, hashtags, influencer_names) | да |
| `task_update` | изменить задачу: job_type, cron, payload, scenario_id, source_ids (частичное, только переданные поля) | да |
| `task_remove` | удалить по имени | да |
| `task_pause` | поставить на паузу / возобновить | да |

При создании/изменении задачи проверяется соответствие payload сценарию:
если сценарий использует `brand_mentions`, а `brands` не переданы — возвращается
`warnings` (не ошибка). Это позволяет анализу работать без фокуса, просто шире.

## Источники в чате

`source_disable` stops collection and keeps the source. `source_delete(source_id)`
permanently removes the source and its analytics after an explicit one-use
confirmation. The runtime accepts only the source ID from the model. It
previews dependency and cascade counts before staging a one-use action,
then binds a server-generated review to that intent. Held sources cannot
be staged. A changed actor, role, source, dependency snapshot or expired
review (ten minutes) requires a fresh review. The agent cannot supply its
own confirmation. This requires current membership, `collection.source.view`
and `collection.source.delete`, using the same dependency checks as Web and CLI. Removing a legacy task through the task manager
retains its search sources in the workspace with collection disabled.

Поиск нового источника: `sources_search(platform="vk", query="дизайн интерьера", kind="group", city="Киров")`
возвращает кандидатов с `external_id`; выбранный кандидат передаётся в
`source_add`. Поиск требует пользовательский токен ВК и разрешённого типа
приложения: при ответе VK `1051` тул возвращает `needs_action: connect_vk`,
а не пустой список.

Предпочтения сценариев (`app/services/ai/scenario_prefs.py`) пишутся в
`agent_memory(scope=scenario_prefs)`: режим группировки и список брендов/конкурентов.
Читаются как дефолты в `scenario_create` и в первом шаге веб-мастера — пустые
поля заполняются, явно выбранные — нет.

Порядок работы с новым сценарием описан в системном промпте
(`SCENARIO_SECTION` в `app/agent/prompts.py`, добавляется в
`build_system_prompt()` независимо от `AGENT_SYSTEM_PROMPT`): цель → шаблон →
поля → промпт → валидация → превью → подтверждение.

Подробности: `docs/agent/AI_PIPELINE_AND_PROMPTS.md` (архитектура, переменные, валидация).

## Лимиты и стоимость

| Параметр | Назначение |
|---|---|
| `AGENT_DAILY_COST_LIMIT` | USD-потолок за сегодня (UTC-день): агент + дайджесты + обучение (`learn`/`reflect`); проверка до и во время цикла |
| `tenant.daily_cost_limit` | Персональный лимит рабочего пространства (перекрывает глобальный) |
| `AGENT_MAX_ITERATIONS` | Макс. раундов tool-calls на одно сообщение |
| `AGENT_HISTORY_LIMIT` | Soft row window aligned to user turns |
| `AGENT_CONTEXT_LIMIT` | Total estimated context including output reserve |
| `AGENT_MAX_TOKENS` / `AGENT_TEMPERATURE` | Параметры `chat()` |
| `AGENT_MODEL` | Явная модель внутри личного каталога действующего пользователя; чужая/неизвестная — авто-выбор в том же каталоге |

Метрика расхода — `tenancy.resolver.daily_cost_today()`: сумма
`AgentMessage.cost` (чат, пишется из `usage["cost"]`), `DigestRun.llm_cost`
(LLM-сводка дайджеста) и `Job.llm_cost` (`learn`/`reflect`, пишется из
`usage["cost"]` ответа `chat_with_fallback` через результат job'а).
Тарифы — из `llm_models` (`llm_client.price_usage_usd`),
столько же записывает `analyze()` в top-level `usage` дайджеста. Дайджест и
`learn`/`reflect` при исчерпанном лимите пропускают LLM-вызов (дайджест при
этом публикуется без LLM-сводки). См. `docs/agent/AGENT_TASKS_QUEUE.md` для
общей картины очереди.

## Tenancy

Каждый чат принадлежит ровно одному рабочему пространству
(`tenant_channels`, резолвится в `app/services/tenancy/resolver.py`).
Вся работа агента выполняется внутри `tenant_scope(tenant_id)` — система
лишний раз фильтрует и пишет только своё, даже если инструмент забудет
указать tenant_id. Подробности: `docs/platform/TENANCY.md`.

## Тесты

`tests/test_agent.py`: confirmation round-trip, отмена, plain answer, лимит
стоимости, незнакомцы игнорируются, listener шлёт ответ в тот же чат, `/help`,
проброс лимитов в `chat()`. Модель и HTTP не дёргаются — `_chat` стабится.

## LLM lifecycle reliability

`llm_model_add/update/delete/test` already exist in `toolset/llm.py` and are
registered by `toolset/__init__.py`. Writes require confirmation and the matching
`llmmodel.create/update/delete` right; the runtime rechecks permissions after
confirmation. Connection testing is read-gated by `llmmodel.view`.

Model tools support `decision` and `custom_endpoint_path` as well as the existing
model types. Delete preview excludes the model being deleted and models on
inactive providers. A non-default deletion does not claim that the fleet has
lost its default. Actual deletion still runs through the shared model manager.


## Aggregate-first analytics tools

The `entities` axis is displayed to users as **По упоминаниям** (people, brands,
organizations). The tool/query value `entities` and `entity_type` filters are unchanged.

`report_period(period="day"|"week", group_by="themes"|"sources"|"entities"|
"intent"|"topic_chains", limit=10, sentiment=None, media=None)` returns compact
zero-LLM groups `{key, count, avg_sentiment}`, total group count and period metadata.
Optional `time_breakdown` includes only per-date counts and average sentiment.
`analytics_chains(days=30, source_id=None, limit=10, sentiment=None, media=None)`
returns the same compact shape with chain IDs as keys. `analytics_chain_detail`
returns daily aggregates. Explicit `limit=0` requests the complete aggregate list.
Positive limits request top N. Raw analyses, prompts and source posts are not tool
results. Preview reports do not build/publish digests or write weekly rollups.

The system prompt requires aggregate-first context, including for custom base
prompts. The existing chat loop selects the cost-efficient text model; no second
narrative LLM call is introduced. `digest_send_now` remains confirmation-gated,
uses the configured quality/default text model for narrative and honors caps.
Quality is configuration, not a price-based estimate. Existing permission gates
are `digestrun.view` for report previews, `aianalytics.view` for chain tools and
`digestrun.create` for manual send. The manual-send change is present in dev via
`6d16436`; [PR #176](https://github.com/Starck43/social-media-ai/pull/176) remains
Draft/open with separate acceptance deferred. Code presence is not a merged-PR
or whole-gate acceptance claim.

## Universal social task interface (P8-T29)

For P22 tools, use the shared [task command contract](../product/UNIVERSAL_TASKS.md#shared-interfaces).
The current [social task tools](AGENT_TASKS_PLAN.md#explicit-task-plans) support the P8 workflow. Chat is
the primary workspace for the task lifecycle; dedicated pages remain directly
accessible for source, scenario, task, schedule and digest management. Current
chat task tools edit the same configuration as those pages; the permitted
collect/analyze journey is accepted in [P8-T39](../audit/p8/p8-t39.md). Bounded plan
previews and one-off research keep recurring-task and digest-send confirmation
gates intact. Chat creates, previews, publishes and launches canonical tasks (including
collection-only plans without a scenario) via `work_task_create`,
`work_task_preview`, `work_task_publish` and `work_task_run`, reopens a saved
card via `work_task_get`, and reads bounded results via `work_task_read_results`.
`task_list`, `task_get`, `task_result`, `task_plan` and `task_digest_send` remain
read/preview/historical-receipt helpers (`task_execute_once` was retired in
P22-T101); see the [field mapping and lifecycle](AGENT_TASKS_PLAN.md#chat-task-journey-p8-t39).
The integrated foundation and its evidence are in
[P8-T29](../audit/p8/p8-t29.md).

## General action ledger (P9-T08)

`AgentAction` and legacy `BotAction` identify one mapper/table. Canonical model:
`app/models/actions/agent_action.py`; root/scheduling imports remain aliases.
`actions_log` includes capability and target; `action_send` stays read-only and
supports a general proposal without mandatory social source/scenario references.
It never calls claim/approve/finish or a provider. `/app/actions/{id}` reviews the
sealed payload and offers CSRF-protected approve/reject/cancel with fresh workspace
rights. Generic manager claims/finishes remain authenticated dry-run simulations.
Idempotency is enforced by the database, transitions by row locks and
actor/hash/expiry/token checks. See [models](MODELS.md#bot_actions-public-agentaction-legacy-botaction).

P9-T01 adds exactly one separate, default-off capability:
[`telegram.bound_message.v1`](../business/ACTION_ACTIVATION.md). An operator allowlist and
fresh workspace-owner/binding authorization gate a manually proposed plain-text
channel message, with review/approval and a separate CSRF execute POST. Its own
committed one-attempt fence and safe receipts do not enable generic action tools,
VK, automatic actions or digest sends. UNKNOWN is never automatically replayed.
Sandbox tests are not live Telegram or production activation evidence.
