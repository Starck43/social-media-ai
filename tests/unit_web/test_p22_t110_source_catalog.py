"""Catalog presentation, URL state and direct readers. Only synthetic records."""

from types import SimpleNamespace as NS
from urllib.parse import urlsplit

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import create_engine

from tests.unit_web.test_p22_t48_source_management import ROOT, _connection, _source, _table_context
from tests.unit_web.test_p22_t103_source_detail import render

__source_only__ = True


def catalog():
    return render(
        "sources",
        **_table_context(
            sources=[_source(7, "Стена"), _source(8, "Канал"), _source(9, "Архив", is_active=False)],
            source_task_counts={7: 2},
            source_connections={7: _connection()},
            stale_sources=NS(ids={7, 8}, never_ids={8}, count=2, active_total=2, never=1, hours=24),
        ),
    )


def test_social_label_is_scoped_to_the_collection_section():
    page = BeautifulSoup(
        render(
            "sources",
            **_table_context(
                sources=[_source(7, "Стена")],
                resources=[NS(title="Отчёты", kind="Папка", path="/reports")],
            ),
        ),
        "html.parser",
    )
    assert page.select_one('[data-source-section="collection"] h2').get_text(strip=True) == "Источники социальных сетей"
    assert page.select_one('[data-source-filter="collection"]').get_text(strip=True) == "Соцсети"
    assert (
        page.select_one('[data-source-row="connected"]').find_parent("section").h2.get_text(strip=True)
        == "Из подключений"
    )


def test_access_freshness_and_usage_are_distinct():
    body = catalog()
    assert ">Доступ</th>" not in body and "Без привязки" not in body
    assert 'aria-label="Доступ: Нужен вход"' in body
    assert body.count("data-source-usage") == 1 and 'title="Связанных задач: 2"' in body
    assert ">Сбор</th>" in body and "Выключен" in body
    assert "Без проверки более 24 ч" in body and "Проверок ещё не было" in body


def test_catalog_restores_filter_query_hash_and_can_reset_no_matches():
    def serve(route):
        path = urlsplit(route.request.url).path
        if path == "/web/sources":
            route.fulfill(content_type="text/html", body=html)
        elif path.startswith("/static/") and (ROOT / "app" / path[1:]).is_file():
            route.fulfill(path=ROOT / "app" / path[1:])
        else:
            route.abort()

    html = catalog()
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.set_default_timeout(3500)
        page.route("**/*", serve)
        page.goto("https://app.invalid/web/sources?tenant_id=7#connect")
        expect(page.locator("[data-sources-connect-panel]")).to_have_count(0)
        page.locator('[data-source-filter="attention"]').click()
        page.locator("[data-source-search]").fill("Стена")
        assert "tenant_id=7" in page.url and page.url.endswith("#connect")
        page.reload()
        expect(page.locator("[data-source-search]")).to_have_value("Стена")
        expect(page.locator('[data-source-filter="attention"]')).to_have_attribute("aria-pressed", "true")
        expect(page.locator("[data-source-row]:visible")).to_have_count(1)
        page.locator("[data-source-search]").fill("not present")
        expect(page.locator("[data-source-empty]")).to_be_visible()
        page.locator("[data-source-reset]").click()
        expect(page.locator("[data-source-search]")).to_be_focused()
        expect(page.locator("[data-source-row]:visible")).to_have_count(3)
        assert "tenant_id=7" in page.url and "source_query=" not in page.url
        browser.close()


def test_count_once_across_owned_legacy_and_plan_links():
    from app.models import Source
    from app.services.collection.source_deletion import _reader_counts, _source_reader_keys
    from app.services.planner.legacy_migration import AGENT_NAMESPACE
    from tests.shared.legacy_schedules import AgentTask

    # Exercise the same projection as the guarded intact-store reader on the synthetic schema.
    def usage(ids):
        return _reader_counts(_source_reader_keys(AgentTask, 7, ids, for_usage=True))

    engine = create_engine("sqlite://", execution_options={"schema_translate_map": {Source.__table__.schema: None}})
    with engine.begin() as db:
        run = db.exec_driver_sql
        run("CREATE TABLE social_sources(id, tenant_id, owner_task_id, owner_card_id)")
        run("CREATE TABLE agent_task_sources(source_id, agent_task_id)")
        run("CREATE TABLE agent_tasks(id, tenant_id)")
        run("CREATE TABLE legacy_task_ids(tenant_id, legacy_namespace, legacy_id, resolution, task_id)")
        run("CREATE TABLE task_bindings(source_id, task_id, revision, tenant_id)")
        for name in ("task_triggers", "task_runs", "task_plan_revisions"):
            run(f"CREATE TABLE {name}(task_id, revision, tenant_id, status)")
        run("INSERT INTO social_sources VALUES(11,7,1,100),(12,7,NULL,NULL)")
        run("INSERT INTO agent_tasks VALUES(1,7),(2,7),(3,8)")
        run("INSERT INTO agent_task_sources VALUES(11,1),(11,2),(11,3)")
        run("INSERT INTO legacy_task_ids VALUES(7,?,1,'mapped',100)", (AGENT_NAMESPACE,))
        run("INSERT INTO task_bindings VALUES(11,100,1,7),(11,101,1,7),(11,102,1,8),(12,101,1,7)")
        run("INSERT INTO task_plan_revisions VALUES(101,2,7,NULL)")
        assert db.execute(usage([11, 12])).all() == [(11, 2)]
        run("INSERT INTO task_triggers VALUES(101,1,7,NULL)")
        assert sorted(db.execute(usage([11, 12])).all()) == [(11, 3), (12, 1)]

        from app.models.planner import Task, TaskParticipant
        from app.web.sources import _visible_source_tasks

        run("CREATE TABLE tasks(id,tenant_id,owner_user_id,assignee_id,visibility,deleted_at)")
        run(f"CREATE TABLE {TaskParticipant.__tablename__}(task_id,tenant_id,user_id,role)")
        run("INSERT INTO tasks VALUES(100,7,4,NULL,'private',NULL),(101,7,5,NULL,'private',NULL)")
        run("INSERT INTO task_bindings VALUES(11,100,2,7),(11,100,3,7)")
        keys = _source_reader_keys(AgentTask, 7, [11], for_usage=True)
        assert sorted(db.scalars(keys.select().with_only_columns(keys.c.reader_id))) == [-2, 100, 101]
        for actor, expected in [(4, [100]), (5, [101]), (6, [])]:
            visible = _visible_source_tasks(keys, (7, actor, "member")).with_only_columns(Task.id)
            assert list(db.scalars(visible)) == expected

        # Historical link rows have no tenant column. Check both endpoints,
        # including missing targets, without disabling the live PostgreSQL guard.
        run("INSERT INTO social_sources VALUES(13,8,NULL,NULL)")
        run("INSERT INTO agent_task_sources VALUES(13,2),(14,2)")
        assert db.execute(usage([13, 14])).all() == []


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("wizard", [False, True], ids=("catalog", "wizard"))
def test_source_table_layout_and_delete_controls(width, theme, wizard):
    """The catalog turns into cards on phones. Only the wizard scrolls horizontally."""
    context = _table_context(
        sources=[_source(7, "Обычный источник"), _source(8, "Связанный источник")],
        delete_blockers={8: "Последний источник задачи"},
        selectable={7},
        platform="vk",
    )
    catalog_page = BeautifulSoup(render("sources", **context), "html.parser")
    content = (
        render("_sources_dialog_content", **context) if wizard else catalog_page.select_one("[data-source-catalog]")
    )
    sheets = [link["href"] for link in catalog_page.select('link[rel="stylesheet"]')]
    assert sheets.count("/static/css/sources-dialog.css") == 1

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": width, "height": 900}, color_scheme=theme)
            page.route("**/*", lambda route: route.abort())
            page.set_content(
                f'<!doctype html><html class="{theme}" lang="ru"><body class="ui-shell" style="margin:0">'
                f'<main style="padding:0 16px">{content}</main></body></html>'
            )
            for href in sheets:
                assert href.startswith("/static/css/")
                page.add_style_tag(path=str(ROOT / "app" / href[1:]))
            region = page.get_by_role("region", name="Таблица источников")
            expect(region).to_have_attribute("tabindex", "0")
            region.focus()
            expect(region).to_be_focused()
            table = region.locator("table")
            headings = table.locator("thead th")
            assert [text.strip() for text in headings.all_text_contents()] == [
                "Название",
                "Платформа",
                "Тип",
                "Статус" if wizard else "Сбор",
                "Действия",
            ]
            assert headings.evaluate_all("cells => cells.every(c => getComputedStyle(c).whiteSpace === 'nowrap')")
            assert table.locator("thead").bounding_box()["height"] < 50
            assert region.evaluate(
                "el => el.getBoundingClientRect().right <= innerWidth && el.clientHeight < innerHeight"
            )
            rows = table.locator("tbody tr")
            expect(rows).to_have_count(2)
            for row in rows.all():
                expect(row.locator(".ui-platform-icon--vk")).to_have_attribute("title", "ВКонтакте")
                expect(row.locator(".sources-table-type")).to_have_text("Пользователь")
            expect(rows.first.locator('form[data-source-review="/web/sources/7/delete-review"]')).to_have_count(1)
            expect(rows.last.locator("form[data-source-review]")).to_have_count(0)
            expect(rows.last.locator(".sources-delete")).to_be_disabled()
            expect(rows.last.locator(".sources-delete")).to_have_attribute("title", "Последний источник задачи")

            mobile_card = width == 390 and not wizard
            assert rows.first.evaluate("el => getComputedStyle(el).display") == ("grid" if mobile_card else "table-row")
            assert region.evaluate("el => el.scrollWidth > el.clientWidth") == (wizard and width == 390)
            if mobile_card:
                assert rows.first.evaluate(
                    "row => Array.from(row.cells).every(c => c.getBoundingClientRect().right <= row.getBoundingClientRect().right + 1)"
                )
            else:
                assert table.bounding_box()["width"] >= (40 if wizard else 36) * 16
            if wizard and width == 390:
                assert region.evaluate("el => { el.scrollLeft = el.scrollWidth; return el.scrollLeft > 0 }")
                assert rows.first.locator(".sources-delete").bounding_box()["x"] < width
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            browser.close()
