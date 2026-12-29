"""Synthetic shell pages only: strict Jinja, no app imports, runtime or DB.

Reuses the isolated home/escaping fixtures. Empty collections are intentional:
this checks shell migration, not complete page functionality or real roles.
"""

import json
import runpy
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Load the actual menu data without importing the application or resolving permissions.
navigation = runpy.run_path(str(ROOT / "app/web/nav.py"))
shell_perms = runpy.run_path(str(ROOT / "tests/shared/template_shell.py"))["shell_perms"]
home = runpy.run_path(str(ROOT / "tests/home_overview_fixtures.py"))
env, out = home["env"], home["OUT"]
detail = runpy.run_path(str(ROOT / "tests/unit_web/test_template_autoescape.py"))["context"](
    "ДлинноеНазваниеБезПробелов" * 5
)
common = {**home["base"], **detail}
common.update(
    nav=navigation["NAV_ITEMS"],
    mobile_nav=navigation["MOBILE_NAV_ITEMS"],
    tenant=home["base"]["tenant"],
    user=home["base"]["user"],
    csrf=home["base"]["csrf"],
    is_superuser=False,  # Legacy template context; platform admins have no web bypass.
    filter_tenant_id=None,
    perms=shell_perms(
        can=lambda *args: True,
        can_manage_workspace=lambda target: target == 7,
        is_owner=True,
        can_open_chat=True,
        workspace_role="owner",
    ),
    perms_can=lambda *args: True,
    is_owner=True,
    messages=[],
    periods=[(7, "7 дней")],
    days=7,
    plural=lambda *args: "анализов",
    grouped_data=dict(
        visible_axes=[], axis="themes", group_counts={}, groups=[], sentiment=None, filter_return_to="/analytics"
    ),
    sentiment_label="Нет данных",
    last_checked=None,
    last_checked_label="Не проверено",
    job_id=None,
    pending_count=0,
    retry_needed=False,
    can_retry=False,
    retry_available=False,
    retry_running=False,
    retry_window_known=False,
    given_up=False,
    given_up_label="",
    running_job_id=None,
    running_job_status=None,
    sort="date",
    sorts=[],
    analytics_url="/analytics",
    axis_label="Тема",
    value="Обзор",
    items=[],
    analysis={"id": 8, "created_at": None, "source": None, "source_id": 7, "analysis_date": None, "llm_model": None},
    window_start=None,
    window_end=None,
    analyzed_at=None,
    platform_name="VK",
    chain_url=None,
    topics=[],
    vk_reactions=False,
    display=dict(
        display_title="Анализ",
        content_statistics=dict(
            total_posts=0,
            total_reactions=0,
            total_comments=0,
            active_users=0,
            avg_reactions_per_post=None,
            avg_comments_per_post=None,
            avg_views_per_post=None,
            total_views=None,
        ),
        coverage=dict(incomplete=False, reasons=[]),
        original_links=[],
        post_evidence=[],
        metrics_legacy={},
        analysis_summary="Мок",
        sentiment=dict(score=None),
        overall_mood="",
        highlights_available=False,
        highlights=[],
    ),
    analytics=dict(
        kpis=dict(total_analyses=0, total_posts=0, peak_users=0, cost_usd=0),
        chains=[],
        engagement=None,
        sentiment_by_user=[],
        activity_by_user=[],
        topics=[],
        entities=[],
        llm=dict(providers={}),
    ),
    selected_period=7,
    selected_group_by="source",
    selected_time_breakdown="day",
    preview_period=("7 дней", "2026-10-07", "2026-10-14"),
    preview_text="",
    runs=[],
    stats=dict(sent=0, failed=0, skipped=0, cost_usd=0, pending=0, running=0, done=0),
    jobs=[],
    signals=dict(overdue_pending=0, stale_running=0, unconfirmed_failed=0),
    job_outcomes={},
    sources_map={},
    retryable=set(),
    cancellable=set(),
    deletable=set(),
    unconfirmed_jobs=set(),
    thresholds={},
    default_start_date="2026-10-14",
    has_source=False,
    has_task=False,
    presets=[],
    llm_models=[],
    llm_strategies=[],
    create=True,
    scenario_id=None,
    analysis_types=[],
    all_analysis_types=[],
    analysis_defaults={},
    available_variables={},
    content_types=[],
    media_types=[],
    pretty_json=lambda obj: json.dumps(obj, ensure_ascii=False),
    show_preview_step=False,
    tab="team",
    visible_tabs=["team"],
    settings_manage=True,
    settings_team_visible=True,
    memberships=[],
    member_names={},
    member_role_keys={},
    role_labels={},
    sources=[],
    scenarios=[],
    tasks=[],
    members=[],
    modes=[],
    connection_banners=[],
    source_connections={},
    empty_state_cta=None,
    running_jobs={},
    unconfirmed_tasks=set(),
    boundary="cloud",
    evidence_rows=[],
    entry_result=None,
    entry_error=None,
    q="",
    next_before_id=None,
    can_delete_unprocessed=False,
    delete_blocker=None,
    digest_link=None,
    denied_section="Источники",
)
scenario = dict(
    id=3,
    name="Сценарий",
    description="",
    is_active=True,
    is_default=False,
    audio_prompt="",
    image_prompt="",
    text_prompt="",
    video_prompt="",
    unified_summary_prompt="",
    text_llm_model_id=None,
    image_llm_model_id=None,
    video_llm_model_id=None,
    max_tokens=1000,
    llm_strategy=None,
)
common["chain"]["evolution"] = []
common["chains"] = []
common["scenario"] = scenario
common["draft"] = {
    **scenario,
    "task_type": "general",
    "include_media": False,
    "thinking_effort": "medium",
    "content_types": [],
    "analysis_types": [],
    "scope": {},
    "base_prompt": "",
    "summary_prompt": "",
    "media_overrides": {},
}


def offline(html):
    for external, local in [
        ("https://cdn.tailwindcss.com/3.4.17", "tailwind.js"),
        ("https://unpkg.com/htmx.org@1.9.12", "htmx.js"),
        ("https://cdn.jsdelivr.net/npm/alpinejs@3.14.1/dist/cdn.min.js", "alpine.js"),
        ("https://cdn.jsdelivr.net/npm/marked@4.3.0/marked.min.js", "marked.js"),
    ]:
        html = html.replace(external, "http://fixture.test/static/vendor/" + local)
    return html


def section_for(name):
    for prefix in ["analytics", "source", "task", "scenario"]:
        if name.startswith(prefix):
            return {"source": "sources", "task": "tasks", "scenario": "scenarios"}.get(prefix, prefix)
    return name


# Keep route-specific data local. Several unrelated templates use names such as
# "page", "mode" and "status" for different types.
task = dict(
    id=5,
    title="Сбор упоминаний бренда",
    description="Проверить публикации",
    version=1,
    href="/web/tasks/5",
    can_edit=True,
    edit_href="/web/tasks/5?edit=1",
    status="todo",
    status_label="Ожидает",
    priority="medium",
    visibility="private",
    visibility_label="Личная",
    assignee_id=None,
    due_at=None,
    due_date=None,
    due_input="",
    due_time_input="",
    recurrence=None,
    trigger=None,
    timezone="Europe/Moscow",
    scenario_name=None,
    platform_label="VK",
    source_names=[],
)
task_list = dict(items=[], scope="mine", can_team=True, status_filter="open", priority_filter="", next_before_id=None)
contexts = {
    "_contact_timeline": dict(section="communications", timeline=dict(contact_id=1, items=[], next_cursor=None)),
    "analytics_detail": dict(chain=[], handoff_available=False),
    "billing_exposure": dict(
        section="settings",
        exposure_unavailable=False,
        exposure_days=7,
        spend=dict(dispatch_count=0),
        unpriced=[],
        zero_price=dict(total=0, models=[]),
    ),
    "chat": dict(scoped_context=None),
    "commands": dict(section="actions", selected_item=None, status_filter="all"),
    "communications": dict(
        active_tab="inbox",
        inbox_threads=[],
        inbox_filter_active=False,
        inbox_load_error=False,
        channel_filter="",
        contact_id_filter=None,
        is_archived_filter=None,
        is_read_filter=None,
        selected_thread_detail=None,
        triage_category_filter="",
        merge_suggestions=[],
        triage_load_error=False,
        can_connect_messages=True,
    ),
    "delivery_signal_open": dict(workspace_id=8),
    "digests": dict(
        can_create=True, can_view=True, history=[], subscriptions=[], available_tasks=[], preview_text=None
    ),
    "documents": dict(source_types=[]),
    "knowledge": dict(source_types=[]),
    "scenarios": dict(has_scenarios=False, scenario_groups=[]),
    "document_management": dict(
        section="documents", can_create=True, editing=None, templates=[], pending=dict(items=[])
    ),
    "file_catalog": dict(
        section="files", mounts=[], selected=None, scan_message=None, files=[], next_url=None, lifecycle=""
    ),
    "file_catalog_detail": dict(
        section="files",
        connection_id=1,
        file=dict(id=1, kind="file", name="Отчёт.pdf", path="/Отчёт.pdf", observed_at="2026-10-14", observations=[]),
    ),
    "folder_permissions": dict(
        section="files",
        policy_csrf=common["csrf"],
        policy=dict(
            connection_id=1,
            label="Отчёты",
            path="/",
            root="/",
            revision=1,
            list_allowed=True,
            read_allowed=True,
            denied_by={},
            rules=[],
        ),
    ),
    "notification_inbox": dict(entries=[], page=1),
    "notification_open": dict(entry=dict(event=dict(id=1, tenant_id=8, title="Обзор", message="Сбор завершён"))),
    "onec_audit": dict(section="settings", filters={}, fields=["id", "action"], rows=[], export_query=""),
    "scenario_wizard": dict(
        task_types=[dict(value="general", label="Общий", description="Свой сценарий")],
        task_type_options=[("general", "Общий", "Свой сценарий")],
        base_templates=[],
        social_catalog=dict(groups=[], platforms=[]),
        focus_catalog=[],
        editor_config=dict(
            create=True,
            models=[
                dict(
                    id=1,
                    name="Тестовая модель",
                    model_id="offline",
                    provider_name="Мок",
                    efforts={},
                    analyze=["text"],
                    is_effective_default=True,
                )
            ],
            taskType="general",
        ),
        selected_model_id=None,
        thinking_efforts=[dict(value="medium", label="Обычный", hint="")],
        initial_template_slug=None,
        duplicate_from_name=None,
        visual_scope=dict(
            custom_intents="",
            custom_keywords="",
            custom_topics="",
            event_based=False,
            intent_categories=[],
            max_keywords=10,
            max_topics=10,
            min_confidence_pct=50,
            relevance_filter=False,
            sentiment_categories=[],
            topic_presets=[],
            toxicity_level="",
        ),
        visual_scope_meta=dict(businessTopics=[], intents=[], sentiment=[], toxicityLevels=[]),
    ),
    "social_brief": dict(
        section="digests",
        error=None,
        inbox_delivery=None,
        can_schedule=True,
        brief=dict(
            start=date(2026, 10, 7),
            end=date(2026, 10, 14),
            timezone="Europe/Moscow",
            notices=[],
            missing_providers=[],
            top=[],
            remaining=[],
        ),
    ),
    "sources": dict(stale_sources=dict(active_total=0, count=0, never=0)),
    "task_calendar": dict(page=task_list, year=2026, month=10, today="2026-10-14", providers=[], can_create=True),
    "task_discovery_sandbox": dict(
        result=None,
        refusal=None,
        city="",
        queries="",
        queries_match="any",
        selected_kinds=["community"],
        source_id=None,
        limit=10,
        vk_sources=[],
    ),
    "task_hub": dict(page=task_list, can_create=True),
    "task_hub_confirm": dict(
        heading="Удаление задачи",
        description="Подтвердите удаление задачи",
        action="/tasks/5/delete",
        kind="delete",
        task_id=5,
        delete_scope="occurrence",
        lines={"Задача": task["title"]},
        submit="Удалить",
        expected_version=1,
        confirmation="local-only",
    ),
    "task_hub_detail": dict(
        task=task,
        can_manage=True,
        actions=dict(actions=[dict(reference="edit")], pending_decisions=[]),
        receipts=[],
        form_error=None,
        run_key="local-only",
    ),
    "task_quick_create": dict(
        context=None,
        origin="",
        origin_id=None,
        thread_id=None,
        current_actor_id=101,
        can_assist=True,
        form_error=None,
        form_notice=None,
    ),
    "task_results_page": dict(
        task=task,
        mode="collection",
        mode_label="Сбор",
        run_count=0,
        last_run_at=None,
        has_denied_artifacts=False,
        collected_items=[],
        unanalyzed_items=[],
        conclusions=[],
        digests=[],
        web_research=[],
    ),
    "task_tracker_confirm": dict(
        source="Переписка",
        excerpt="Подготовить обзор",
        effect="Создать задачу",
        confirmation="local-only",
        back="/web/tasks",
    ),
    "telegram_accounts": dict(section="settings", accounts=[], account_error=None, account_csrf=common["csrf"]),
    "telegram_source_account": dict(
        section="settings",
        source_error=None,
        runtime_enabled=False,
        picker=dict(
            can_edit=True,
            choices=[],
            source=dict(name="Новости", source_id=7, external_id="news", selection_state="unselected"),
        ),
    ),
    "telegram_workspace_grants": dict(
        section="settings",
        accounts=[],
        active_grants=[],
        can_attach=True,
        grant_csrf=common["csrf"],
        grant_error=None,
        grants=[],
        sources_next_after=None,
        telegram_sources=[],
    ),
    "trusted_hosts": dict(section="admin", hosts=[], can_write=True),
    "web_research": dict(
        section="knowledge",
        status=dict(
            label="Офлайн",
            note="Тестовый режим",
            chromium_default_active=False,
            budget=dict(daily_remaining=5, daily_quota=5, max_fetches_per_run=2),
        ),
        active_preset="",
        query="",
        target_url="",
        run_result=None,
        saved_snapshots=[],
        can_save_evidence=True,
    ),
}


names = []
for path in sorted((ROOT / "app/web/templates/web").glob("*.html")):
    if '{% extends "web/base.html" %}' not in path.read_text():
        continue
    c = {**common, "section": section_for(path.stem)}
    c.update(contexts.get(path.stem, {}))
    html = env.get_template("web/" + path.name).render(**c)
    (out / (path.stem + ".html")).write_text(offline(html))
    names.append(path.stem)
# Read-only representative paths; these mock permission decisions, not authentication.
for name in ["source_detail", "task_hub_detail", "scenario_wizard", "scenarios", "settings", "chat"]:
    c = {
        **common,
        **contexts.get(name, {}),
        "is_owner": False,
        "can_manage": False,
        "can_update": False,
        "settings_manage": False,
        "settings_team_visible": False,
        "member_level": dict(label="Наблюдатель", hint="Просмотр разрешённых материалов"),
        "can_delete": False,
        "section": section_for(name),
        "perms_can": lambda *args: args[-1] == "view",
        "perms": shell_perms(
            can=lambda *args: args[-1] == "view",
            can_manage_workspace=lambda *args: False,
            is_owner=False,
            can_open_chat=True,
            workspace_role="VIEWER",
        ),
    }
    (out / (name + "-viewer.html")).write_text(offline(env.get_template("web/" + name + ".html").render(**c)))
    names.append(name + "-viewer")
panel = env.from_string(
    '{% extends "web/base.html" %}{% block page_heading %}Контекст{% endblock %}'
    '{% block right_panel %}<p>Разрешённый мок-контекст</p><button type="button">Действие</button>{% endblock %}'
)
(out / "panel.html").write_text(offline(panel.render(**common)))
names.append("panel")
invite = {
    **common,
    "issued_invite": dict(
        role="Viewer",
        expires="2026-10-21",
        code="MOCK-CODE",
        link="http://fixture.test/web/invite/MOCK-CODE",
        qr_svg='<svg aria-label="Мок QR"></svg>',
    ),
    "invite_roles": [
        dict(key="viewer", label="Viewer", hint="Чтение"),
        dict(key="manager", label="Manager", hint="Управление"),
    ],
    "invite_default": "viewer",
    "invite_days": [1, 7, 30],
    "open_invites": [dict(id=1, role="Viewer", created="2026-10-14", expires="2026-10-21", uses=0)],
}
(out / "invite-partial.html").write_text(env.get_template("web/_invite_dialog.html").render(**invite))
(out / "pages.json").write_text(json.dumps(names))
print(f"Rendered {len(names)} additional strict synthetic fixtures; no app imports or DB.")
