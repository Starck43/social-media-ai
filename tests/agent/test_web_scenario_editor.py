"""Scenario editor `/scenarios/{id}` (docs/platform/API.md).

The editor posts the *whole* scenario as one form, so these tests treat the
rendered form as the contract: they scrape the inputs off the page instead of
hardcoding a field list, which keeps them from drifting when a column is added.

Two invariants get the most attention, because both were live bugs here:

* `scenario_save` must pass `tenant_id` explicitly. Every other `/app` route
  does; relying only on the manager's implicit guard means a superuser request
  (which holds a bypass) resolves rows by id alone.
* Clearing `is_default` must not reach another workspace — an unscoped
  `filter(...).update(...)` unsets the default globally.
"""

from __future__ import annotations

import json
import re

from app.types.enums.bot_types import BotTriggerType
from tests.security.test_web_permissions import (  # noqa: F401 — shared web harness
    CSRF_RE,
    DENIED,
    AsyncClient,
    PlatformRoleType,
    User,
    WorkspaceRoleType,
    _client,
    _csrf,
    _drop,
    _invitee,
    _login,
    _name,
    _register,
)

# ── harness ────────────────────────────────────────────────────────────────


async def _scenario(tenant_id: int, name: str, **overrides) -> int:
    """Create a scenario owned by `tenant_id`, overriding any column by keyword.

    `tenant_id` is passed explicitly: `tests/conftest.py` patches `is_bypass()`
    to True, so the ambient scope would otherwise leave the row unowned and every
    later `tenant_id=` lookup would miss.
    """
    from app.models import AgentScenario

    fields: dict = {
        "tenant_id": tenant_id,
        "name": name,
        "description": "created by tests",
        "is_active": True,
    }
    fields.update(overrides)
    row = await AgentScenario.objects.create(**fields)
    return row.id


PROMPT_SAVED = "Новый промпт из редактора"


# ── harness ────────────────────────────────────────────────────────────────
async def _editor_payload(page_text: str) -> dict[str, str | list[str]]:
    """Every enabled form control on the editor page, mirroring browser serialization."""
    payload: dict[str, str | list[str]] = {}
    multi_names = {"analysis_types"}

    for m in re.finditer(r"<input\b([^>]+)>", page_text, re.S):
        attrs = m.group(1)
        name_m = re.search(r'\bname="([a-z_0-9]+)"', attrs)
        if not name_m:
            continue
        name = name_m.group(1)
        if name == "_csrf":
            continue
        type_m = re.search(r'\btype="([a-z]+)"', attrs, re.I)
        input_type = (type_m.group(1) if type_m else "text").lower()
        val_m = re.search(r'\bvalue="([^"]*)"', attrs)
        value = val_m.group(1) if val_m else ("on" if input_type == "checkbox" else "")

        if input_type in {"radio", "checkbox"}:
            if not re.search(r"(?<![\w-])checked(?:\s*=|\s|>|$)", attrs, re.I):
                continue
            if name in multi_names:
                existing = payload.get(name)
                if isinstance(existing, list):
                    existing.append(value)
                else:
                    payload[name] = [value]
                continue

        payload[name] = value

    for m in re.finditer(r'<textarea\b[^>]*name="([a-z_0-9]+)"[^>]*>(.*?)</textarea>', page_text, re.S):
        payload[m.group(1)] = m.group(2).strip()

    for m in re.finditer(r'<select\b[^>]*name="([a-z_0-9]+)"[^>]*>(.*?)</select>', page_text, re.S):
        name, body = m.group(1), m.group(2)
        selected = re.search(r'<option\b[^>]*value="([^"]*)"[^>]*\bselected\b', body, re.I | re.S)
        payload[name] = selected.group(1) if selected else ""

    payload["_csrf"] = CSRF_RE.search(page_text).group(1)
    return payload


# ── reading the editor ──────────────────────────────────────────────────────
async def _open_editor(client: AsyncClient, scenario_id: int) -> tuple[int, dict[str, str]]:
    """The editor page, ready to be posted back unchanged."""
    page = await client.get(f"/scenarios/{scenario_id}")
    return page.status_code, await _editor_payload(page.text)


async def test_editor_renders_the_prompts_of_a_scenario() -> None:
    """The guards left the scenario with migration 0073 (they are the task's now),
    so what this page has to show are the analysis settings."""
    async with await _client() as client:
        user, tenant_id = await _register(client, "ScEdit")
        scenario_id = await _scenario(
            tenant_id,
            _name("edited"),
            base_prompt="original text prompt",
            max_tokens=512,
        )
        try:
            page = await client.get(f"/scenarios/{scenario_id}")
            assert page.status_code == 200
            assert "original text prompt" in page.text, "the saved prompt must be visible in the editor"
            assert 'name="max_tokens"' not in page.text, "response token limit is internal config only"
            assert 'name="is_default"' not in page.text, "default workspace toggle was removed"
            assert 'name="trigger_type"' not in page.text
            assert 'name="rate_limit_per_hour"' not in page.text
        finally:
            await _drop(user, tenant_id)


async def test_list_links_every_scenario_to_its_editor() -> None:
    async with await _client() as client:
        user, tenant_id = await _register(client, "ScLink")
        scenario_id = await _scenario(tenant_id, _name("linked"))
        try:
            page = await client.get("/scenarios")
            assert page.status_code == 200
            assert f"/scenarios/{scenario_id}" in page.text, "the list must reach the editor"
        finally:
            await _drop(user, tenant_id)


async def test_foreign_scenario_id_reads_as_not_found() -> None:
    owner = viewer = None
    other_tenant = viewer_tenant = foreign_id = None
    try:
        async with await _client() as c:
            owner, other_tenant = await _register(c, "ScForeignOwner")
            foreign_name = _name("foreign")
            foreign_id = await _scenario(other_tenant, foreign_name)

        async with await _client() as m:
            viewer, viewer_tenant = await _register(m, "ScForeignViewer")
            # The handler answers "not found" by bouncing to the list with a
            # flash. The list itself is not tenant-scoped under the test's
            # bypass patch, so assert on the editor never opening.
            resp = await m.get(f"/scenarios/{foreign_id}")
            assert 'id="sc-prompt-text"' not in resp.text, "another workspace's scenario must not open"

            list_page = await m.get("/scenarios")
            form = await _editor_payload(list_page.text)
            resp = await m.post(
                f"/scenarios/{foreign_id}",
                data={"name": "hijacked", "_csrf": form["_csrf"]},
            )
            assert "hijacked" not in resp.text

            from app.core.tenant_context import tenant_scope
            from app.models import AgentScenario

            with tenant_scope(bypass=True):
                row = await AgentScenario.objects.get(id=foreign_id, tenant_id=other_tenant)
            assert row.name == foreign_name, "a foreign write must not land"
    finally:
        await _drop(viewer, viewer_tenant)


# ── saving ──────────────────────────────────────────────────────────────────


async def test_saving_the_editor_writes_the_edited_fields() -> None:
    from app.core.tenant_context import tenant_scope
    from app.models import AgentScenario

    async with await _client() as client:
        user, tenant_id = await _register(client, "ScSave")
        scenario_id = await _scenario(tenant_id, _name("saved"), max_tokens=333)
        try:
            _, form = await _open_editor(client, scenario_id)
            form["name"] = _name("renamed")
            form["task_type"] = "mail"
            form["thinking_effort"] = "high"
            form["base_prompt"] = f"{PROMPT_SAVED}: {{text}}"
            form["max_tokens"] = "11"
            form["is_active"] = "on"

            resp = await client.post(f"/scenarios/{scenario_id}", data=form)
            assert resp.status_code == 200
            assert "сохран" in resp.text.lower()

            with tenant_scope(tenant_id):
                row = await AgentScenario.objects.get(id=scenario_id, tenant_id=tenant_id)
            assert row.name == form["name"]
            assert row.task_type == "social", "task_type is immutable after creation"
            assert row.thinking_effort == "high"
            assert row.base_prompt == f"{PROMPT_SAVED}: {{text}}"
            assert row.max_tokens == 333, "web editor must not overwrite internal max_tokens"
            assert row.is_active is True
        finally:
            await _drop(user, tenant_id)


async def test_model_popover_saves_numeric_id_and_never_posts_none() -> None:
    """Regression: 'Выберите модель из списка' on every wizard save.

    Model popovers used to render `value="None"` for an unset model (the caller
    stringified the id with Jinja's `|string`), so saving the wizard — even with
    a freshly picked model — posted the literal "None" and the id validation
    rejected it. The popover macro now normalizes None to '' and the editors
    pass the raw id; saving a picked model must land as an int.
    """
    from app.core.tenant_context import tenant_scope
    from app.models import AgentScenario, LLMModel, LLMProvider

    async with await _client() as client:
        user, tenant_id = await _register(client, "ScModelPick")
        provider = await LLMProvider.objects.create(
            uid=_name("popprov"),
            name="PopRegrProvider",
            api_format="openai",
            base_url="https://api.popreg.test/v1",
            is_active=True,
            owner_user_id=user.id,
        )
        glm = await LLMModel.objects.create(
            provider_id=provider.id,
            name="GLM Fail (free)",
            model_id="zai-org/GLM-fail",
            model_type="text,image",
            is_active=True,
            owner_user_id=user.id,
        )
        qwen = await LLMModel.objects.create(
            provider_id=provider.id,
            name="Qwen Works",
            model_id="nvidia/Qwen-works",
            model_type="text,image",
            is_active=True,
            owner_user_id=user.id,
        )
        scenario_id = await _scenario(tenant_id, _name("model-pick"))
        try:
            page = await client.get(f"/scenarios/{scenario_id}")
            assert f'data-popover-option="{qwen.id}"' in page.text, "popover options carry the numeric model id"
            assert 'value="None"' not in page.text, "an unset model must not render the literal None"

            form = await _editor_payload(page.text)
            assert form.get("llm_model_id") == "", "an unset model stays empty, not 'None'"
            form["llm_model_id"] = str(qwen.id)

            resp = await client.post(f"/scenarios/{scenario_id}", data=form)
            assert "Выберите модель" not in resp.text, "a numeric model id must save cleanly"
            with tenant_scope(tenant_id):
                row = await AgentScenario.objects.get(id=scenario_id, tenant_id=tenant_id)
            assert row.text_llm_model_id == qwen.id
        finally:
            from sqlalchemy import delete

            from app.core.database import async_session_maker
            from app.core.personal_catalog_context import catalog_execution_scope
            from app.models import LLMCatalog

            with catalog_execution_scope(user.id):
                await LLMModel.objects.filter(provider_id=provider.id).delete()
                await LLMProvider.objects.filter(id=provider.id).delete()
            async with async_session_maker() as session, session.begin():
                await session.execute(delete(LLMCatalog).where(LLMCatalog.owner_user_id == user.id))
            await _drop(user, tenant_id)


async def test_wizard_hides_classifiers_and_never_succeeded_models() -> None:
    """Regression: a safety classifier was selectable for text analysis and only
    manifested as failed runs («модель не ответила»). The picker now hides
    classifier families and fleets with zero successes ever; a model already
    wired into the draft stays listed so the operator can see what is set."""
    from app.core.tenant_context import tenant_scope
    from app.models import AgentScenario, LLMModel, LLMProvider

    scenario_id = None
    provider = None
    user = tenant_id = None
    try:
        async with await _client() as client:
            user, tenant_id = await _register(client, "ScSuitable")
            provider = await LLMProvider.objects.create(
                uid=_name("suitprov"),
                name="SuitRepoProvider",
                api_format="openai",
                base_url="https://api.suitrepo.test/v1",
                is_active=True,
                owner_user_id=user.id,
            )
            guard = await LLMModel.objects.create(
                provider_id=provider.id,
                name="Guardian 4 Moderation",
                model_id="vendor/llama-guard-4",
                model_type="text,image",
                is_active=True,
                owner_user_id=user.id,
            )
            ghost = await LLMModel.objects.create(
                provider_id=provider.id,
                name="Ghost Free",
                model_id="vendor/ghost-free",
                model_type="text,image",
                is_active=True,
                use_count=5,
                fail_count=5,
                owner_user_id=user.id,
            )
            qwen = await LLMModel.objects.create(
                provider_id=provider.id,
                name="Qwen Works",
                model_id="vendor/qwen-works",
                model_type="text,image",
                is_active=True,
                use_count=4,
                fail_count=0,
                owner_user_id=user.id,
            )
            scenario_id = await _scenario(tenant_id, _name("suitable"))

            page = await client.get(f"/scenarios/{scenario_id}")
            assert "Guardian 4 Moderation" not in page.text, "a classifier must not be offered"
            assert "Ghost Free" not in page.text, "a never-succeeded fleet must not be offered"
            assert "Qwen Works" in page.text, "a working model stays offered"

            # A model already wired into the scenario is never a mystery: it
            # stays listed (and hint-labelled) so the operator can switch away.
            await AgentScenario.objects.update_by_id(scenario_id, text_llm_model_id=ghost.id)
            page = await client.get(f"/scenarios/{scenario_id}")
            assert "Ghost Free" in page.text, "the wired model must remain visible"
    finally:
        if scenario_id:
            await AgentScenario.objects.filter(id=scenario_id).delete()
        if provider is not None and user is not None:
            from sqlalchemy import delete

            from app.core.database import async_session_maker
            from app.core.personal_catalog_context import catalog_execution_scope
            from app.models import LLMCatalog

            with catalog_execution_scope(user.id):
                await LLMModel.objects.filter(provider_id=provider.id).delete()
                await LLMProvider.objects.filter(id=provider.id).delete()
            async with async_session_maker() as session, session.begin():
                await session.execute(delete(LLMCatalog).where(LLMCatalog.owner_user_id == user.id))
        if user is not None:
            await _drop(user, tenant_id)


async def test_saving_editor_ignores_legacy_default_flag_across_workspaces() -> None:
    """Default workspace checkbox and route are removed; posting is_default does not mutate any workspace."""
    from app.core.tenant_context import tenant_scope
    from app.models import AgentScenario

    first_owner = second_owner = None
    first_tenant = second_tenant = first_id = second_id = None
    try:
        async with await _client() as c:
            first_owner, first_tenant = await _register(c, "ScDefA")
            first_id = await _scenario(first_tenant, _name("default-a"), is_default=False)
            second_owner, second_tenant = await _register(c, "ScDefB")
            second_id = await _scenario(second_tenant, _name("default-b"), is_default=True)

        async with await _client() as m:
            await _login(m, first_owner.username)
            page = await m.get(f"/scenarios/{first_id}")
            assert 'name="is_default"' not in page.text
            form = await _editor_payload(page.text)
            form["is_default"] = "on"
            resp = await m.post(f"/scenarios/{first_id}", data=form)
            assert resp.status_code == 200

        with tenant_scope(bypass=True):
            first_now = await AgentScenario.objects.get(id=first_id, tenant_id=first_tenant)
            untouched = await AgentScenario.objects.get(id=second_id, tenant_id=second_tenant)
        assert first_now.is_default is False
        assert untouched.is_default is True, "the other workspace's default must survive"
    finally:
        await _drop(first_owner, first_tenant)
        await _drop(second_owner, second_tenant)


async def test_a_read_only_member_cannot_save_the_scenario() -> None:
    from app.core.tenant_context import tenant_scope
    from app.models import AgentScenario

    owner = member = None
    tenant_id = scenario_id = None
    try:
        async with await _client() as c:
            owner, tenant_id = await _register(c, "ScROwner")
            scenario_id = await _scenario(tenant_id, _name("guarded"))
            member = await _invitee("ScRViewer", WorkspaceRoleType.VIEWER, tenant_id, "secret-password-1")

        async with await _client() as m:
            await _login(m, member.username)
            # A viewer is not offered the section at all; the page answers 403
            # with a reason, and a crafted POST is still refused on its own.
            page = await m.get(f"/scenarios/{scenario_id}")
            assert page.status_code == 403
            resp = await m.post(
                f"/scenarios/{scenario_id}",
                data={"name": "sneaky", "is_active": "on", "_csrf": CSRF_RE.search(page.text).group(1)},
            )
            assert resp.status_code == 403  # the redirect back lands on the refused section
            assert DENIED in resp.text

            with tenant_scope(tenant_id):
                row = await AgentScenario.objects.get(id=scenario_id, tenant_id=tenant_id)
            assert row.name != "sneaky", "a hidden form is not the check — the write must not land"
    finally:
        await _drop(member, tenant_id)
        await _drop(owner, tenant_id)


# ── removed legacy routes ──────────────────────────────────────────────────


async def test_removed_test_trigger_and_set_default_routes_return_not_found() -> None:
    """Legacy trigger-dry-run and workspace set-default endpoints were deleted cleanly."""
    async with await _client() as client:
        user, tenant_id = await _register(client, "ScDeadRoutes")
        scenario_id = await _scenario(tenant_id, _name("dead"))
        try:
            _, form = await _open_editor(client, scenario_id)
            trig_resp = await client.post(
                f"/scenarios/{scenario_id}/test-trigger",
                data={"_csrf": form["_csrf"], "sample_text": "тест"},
            )
            assert trig_resp.status_code in (404, 405)

            def_resp = await client.post(
                "/scenarios/set-default",
                data={"_csrf": form["_csrf"], "scenario_id": str(scenario_id)},
            )
            assert def_resp.status_code in (404, 405, 422)
        finally:
            await _drop(user, tenant_id)
