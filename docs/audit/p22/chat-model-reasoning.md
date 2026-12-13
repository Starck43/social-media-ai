# Chat model reasoning — P22-T20 and P22-T21 follow-up

Independent gpt-6-sol review against 168a5bfb, direct integration into origin/dev.

> ACCEPTED d064dcdeecb22cbf61b0265df569e167df549c56 — selected-model reasoning effort is capability-gated and excluded from fallback; scoped UI and DB evidence passed. No live provider claim.

The four pending preview files are preserved as 740a5826. SQLAdmin declares supported Chat Completions
values per model. Selecting the model alone restores the provider default. Automatic model selection and
fallback omit effort. The scenario prompt preference remains separate.

Provider references for operator configuration (2026-12-13)

- [Mercury 3](https://docs.inceptionlabs.ai/capabilities/reasoning-efforts.md) supports instant, low, medium, high.
- [Zro DeepSeek V4.1 Flash](https://zro.moonmath.ai/docs/models/deepseek-v4.1-flash) supports none, low, high, max.
- [River GLM-5.3-Flash](https://docs.river.ai/guides/inference-controls/) supports low, high, max.
- Omit unknown levels and dynamically routed models.

## Verification

The local isolated PostgreSQL recipe in the [P22-T26 card](../../archive/tasks/p22-t26.md) ran in
/tmp/social-P22-T26-chat with 0173 then 0172 downgrade and 0172 then 0173 upgrade, followed by

```sh
.venv/bin/python -m pytest -q --tb=short tests/admin/test_admin_llm_catalog_scope.py tests/web/test_chat_reasoning.py tests/unit_web/test_p20_t08_chat_workspace.py tests/agent/test_p22_t21_context.py tests/agent/test_agent_model_fallback.py tests/ai/test_p21_t13_catalog_consumers.py tests/ai/test_p21_t13_catalog_grants.py tests/ai/test_personal_catalog_unit.py tests/web/test_p22_t14_task_chat.py tests/web/test_p8_t44_chat_attachments.py
```

Exit 0, 194 passed, 12 warnings. Verified isolated schema absent. Earlier failures exposed a stale
catalog shape assertion and a template harness missing shell globals and filters. SQLAdmin form generation
checked initial, multi-select, clear and invalid values. node --check app/static/js/chat.js,
node tests/unit_web/p22_t20.cjs and git diff --check 168a5bfb passed. Mocked Jinja with local chat CSS,
native form interception and chatApp filter calls passed in Chromium and WebKit at 375, 530 and 1150 px.
No live provider, public migration or deployment covered by this evidence.
