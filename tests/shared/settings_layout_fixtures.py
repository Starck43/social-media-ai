"""Standalone strict settings fixtures: no app, DB, secrets or provider imports."""

from __future__ import annotations

import argparse
import runpy
from pathlib import Path
from types import SimpleNamespace as NS

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from tests.shared.template_shell import shell_perms, shell_user

ROOT = Path(__file__).resolve().parents[2]
MODES = (
    "account",
    "owner-tariff",
    "member-tariff",
    "notifications",
    "no-workspace",
    "member-workspace",
    "member-team",
    "owner-workspace",
    "owner-team",
    "team-empty",
    "agent",
    "agent-error",
    "channels",
    "channels-empty",
    "connections",
    "operator",
)


def environment():
    env = Environment(
        loader=FileSystemLoader(ROOT / "app/web/templates"),
        autoescape=select_autoescape(),
        undefined=StrictUndefined,
        extensions=["jinja2.ext.do"],
    )
    env.filters["ui_label"] = str
    env.filters["human_dt"] = lambda value, **kwargs: str(value or "")
    env.globals["static_v"] = lambda path: "http://fixture.test/static/" + path
    env.globals["url_for"] = lambda name, path: "http://fixture.test/static/" + path
    return env


def context(mode):
    workspace = mode != "no-workspace"
    manage = mode in {
        "owner-workspace",
        "owner-tariff",
        "owner-team",
        "team-empty",
        "agent",
        "agent-error",
        "channels",
        "channels-empty",
    }
    tab = {
        "no-workspace": "account",
        "member-workspace": "workspace",
        "owner-workspace": "workspace",
        "member-team": "team",
        "owner-team": "team",
        "team-empty": "team",
        "operator": "workspace",
        "agent-error": "models",
        "agent": "models",
        "owner-tariff": "tariff",
        "member-tariff": "tariff",
        "channels": "workspace",
        "channels-empty": "workspace",
    }.get(mode, mode)
    tenant = NS(
        id=7,
        name="Мониторинг рынка",
        timezone="Europe/Kirov",
        daily_cost_limit=5.0,
        slug="monitor",
        plan="free",
        max_sources=3,
        agent_model_id=31,
        agent_reasoning_effort="high",
        agent_max_tokens=1024,
        agent_temperature=0.3,
        agent_system_prompt="Отвечай кратко и по делу.",
    )
    perms = shell_perms(
        can=lambda *args: True,
        can_manage_workspace=lambda target: manage and target == 7,
        can_manage_member=lambda role, target=None: manage and (target is None or target != "owner" or role == "owner"),
        can_open_chat=workspace,
        is_owner=manage,
        is_superuser_role=mode == "operator",
        workspace_role="owner" if manage else "viewer",
    )
    return dict(
        section="settings",
        tab=tab,
        # The shared render() context always carries this flag (deps.py); the
        # fixture mirrors the production default.
        file_catalog_enabled=False,
        tenant=tenant if workspace else None,
        user=shell_user(
            id=101,
            username="sergey",
            email="sergey@fixture.invalid",
            role=None,
            has_admin_access=lambda: mode == "operator",
        ),
        workspaces=[],
        nav=[
            NS(key=key, href=href, label=label, ready=True, icon=icon)
            for key, href, label, icon in [
                ("dashboard", "/", "Дашборд", "home"),
                ("sources", "/sources", "Источники", "sources"),
                ("tasks", "/tasks", "Задачи", "tasks"),
                ("analytics", "/analytics", "Аналитика", "analytics"),
                ("digests", "/digests", "Рассылки", "document"),
                ("chat", "/chat", "Чат с агентом", "chat"),
            ]
        ],
        mobile_nav=[
            NS(key=key, href=href, label=label, ready=True, icon=icon)
            for key, href, label, icon in [
                ("dashboard", "/", "Дашборд", "home"),
                ("chat", "/chat", "Чат с агентом", "chat"),
                ("tasks", "/tasks", "Задачи", "tasks"),
            ]
        ],
        csrf="fixture-csrf",
        messages=[],
        flashes=[],
        request=NS(query_params={}),
        perms=perms,
        is_superuser=False,
        settings_manage=manage,
        settings_team_visible=manage,
        member_level=(
            None if manage or not workspace else NS(label="Наблюдатель", hint="Просмотр разрешённых материалов")
        ),
        visible_tabs=(
            ["account", "tariff", "models", "connections", "notifications", "workspace", "team"]
            if workspace
            else ["account", "tariff", "models", "notifications"]
        ),
        workspace_summary=dict(name=tenant.name, timezone=tenant.timezone),
        memberships=(
            []
            if mode == "team-empty"
            else [
                NS(id=1, user_id=101, ai_chat_enabled=True),
                NS(id=2, user_id=102, ai_chat_enabled=True),
                NS(id=3, user_id=103, ai_chat_enabled=False),
            ]
        ),
        member_names={101: "Сергей Шабалин", 102: "Анна Смирнова", 103: "ОченьДлинноеИмяБезПробелов" * 4},
        member_role_keys={1: "owner", 2: "editor", 3: "viewer"},
        role_labels={"owner": "Владелец", "editor": "Редактор", "viewer": "Наблюдатель"},
        workspace_plan="free",
        workspace_budget=5.0,
        plans=["free", "pro"],
        plan_labels={"free": "Базовый", "pro": "Профессиональный"},
        plan_rows=[dict(key="max_sources", label="Источники", free=3, pro=30)],
        plan_usage={"max_sources": "2/3"},
        llm_catalog=dict(
            providers=[
                dict(
                    id=21,
                    name="Provider",
                    uid="fixture",
                    base_url="https://fixture.invalid",
                    has_api_key=True,
                    is_active=True,
                    models=[
                        dict(
                            id=i,
                            name=f"Model {i}",
                            model_id=f"api-{i}",
                            model_type="text",
                            success_count=9,
                            fail_count=1,
                            has_recent_error=False,
                            is_active=True,
                            is_default=i == 31,
                        )
                        for i in (31, 32)
                    ],
                )
            ],
            effective_default_model_id=31,
        ),
        llm_chat_model_id=31,
        llm_reopen_test=True,
        llm_provider_choices=[],
        settings_tenant_id=7,
        model_probe_result=dict(
            model_id=31,
            ok=mode != "agent-error",
            owner_user_id=101,
            mode="local",
            limit_hint=None,
            text=(
                "Статус модели и локальный mock проверены"
                if mode != "agent-error"
                else "Модель недоступна: выберите другую модель"
            ),
        ),
        channels=(
            []
            if mode == "channels-empty"
            else [
                NS(
                    id=12,
                    title="Команда маркетинга",
                    channel="telegram",
                    kind="group",
                    chat_id="fixture",
                    is_active=True,
                    is_digest_target=True,
                )
            ]
        ),
        connections=[
            dict(
                platform="vk",
                title="ВКонтакте",
                purpose="Сбор данных с вашим личным доступом",
                is_oauth=True,
                status=NS(
                    state="missing",
                    tone="neutral",
                    label="Не подключено",
                    detail="Подключите аккаунт",
                    is_configured=False,
                    can_connect=True,
                ),
                manual_kinds=[("user_token", "Личный токен")],
                rows=[],
                manual_hint="Резервный способ подключения",
                details=None,
            )
        ],
    )


def invite_context(state="open"):
    c = context("owner-team")
    c.update(
        issued_invite=(
            dict(
                qr_svg=None,
                code="FIXTURE-ONLY",
                link="http://fixture.test/invite/fake",
                role="Наблюдатель",
                expires="26.10.2026",
            )
            if state == "issued"
            else None
        ),
        invite_roles=[
            NS(key="viewer", label="Наблюдатель", hint="Просмотр материалов"),
            NS(key="editor", label="Редактор", hint="Работа с материалами"),
        ],
        invite_default="viewer",
        invite_days=[1, 7, 30],
        open_invites=(
            []
            if state == "empty"
            else [dict(id=42, role="Наблюдатель", created="19.10.2026", expires="26.10.2026 UTC", uses="0 из 1")]
        ),
    )
    return c


def offline(html):
    for source, target in [
        ("https://cdn.tailwindcss.com/3.4.17", "tailwind.js"),
        ("https://cdn.jsdelivr.net/npm/alpinejs@3.14.1/dist/cdn.min.js", "alpine.js"),
        ("https://unpkg.com/htmx.org@1.9.12", "htmx.js"),
    ]:
        html = html.replace(source, "http://fixture.test/static/vendor/" + target)
    return html


def render_access(env, out):
    """Owner and restricted workspace contexts for web_workspace_access.cjs."""
    navigation = runpy.run_path(str(ROOT / "app/web/nav.py"))
    for name in ("owner", "guest", "owner-team", "guest-team", "guest-chat-denied"):
        guest = name.startswith("guest")
        mode = ("member" if guest else "owner") + ("-team" if name.endswith("team") else "-workspace")
        data = context(mode)
        data["tenant"].id = 8 if guest else 7
        data["perms"].can_open_chat = not guest
        data["perms"].can = lambda *args: not guest
        for key, items in (("nav", "NAV_ITEMS"), ("mobile_nav", "MOBILE_NAV_ITEMS")):
            data[key] = [
                item for item in navigation[items] if not guest or (not item.required_permission and item.key != "chat")
            ]
        data["workspaces"] = [
            NS(tenant=NS(id=7, name="Моё пространство"), active=not guest, is_owner=True, role="owner"),
            NS(tenant=NS(id=8, name="Команда"), active=guest, is_owner=False, role="viewer"),
        ]
        data["memberships"] = [
            NS(id=21, user_id=101, ai_chat_enabled=True),
            NS(id=33, user_id=102, ai_chat_enabled=True),
        ]
        data["member_role_keys"] = {21: "owner", 33: "editor"}
        denied = name.endswith("denied")
        if denied:
            data.update(section="chat", denied_section="Чат")
        template = "web/section_denied.html" if denied else "web/settings.html"
        (out / f"access-{name}.html").write_text(offline(env.get_template(template).render(**data)))


def render(out):
    out.mkdir(parents=True, exist_ok=True)
    env = environment()
    render_access(env, out)
    for mode in MODES:
        html = env.get_template("web/settings.html").render(**context(mode))
        html = offline(html)
        (out / f"settings-{mode}.html").write_text(html)
    for state in ["open", "empty", "issued"]:
        (out / f"invites-{state}.html").write_text(
            env.get_template("web/_invite_dialog.html").render(**invite_context(state))
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    render(parser.parse_args().out)
    print(f"Rendered {len(MODES)} settings states, 5 access states and 3 invitation states; synthetic only.")
