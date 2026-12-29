"""Headless Chromium browser tests for P23-T10 Documents transaction chains UI."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlsplit

import pytest
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape
from playwright.sync_api import expect, sync_playwright

from app.services.knowledge import document_chains as dc
from tests.shared.evidence_fixtures import evidence_row

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def _jinja_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(ROOT / "app/web/templates"),
        autoescape=select_autoescape(),
        undefined=StrictUndefined,
        extensions=["jinja2.ext.do"],
    )
    env.filters["ui_label"] = str
    env.filters["human_dt"] = lambda val, **kw: str(val or "")
    env.globals["static_v"] = lambda path: "http://docs.test/static/" + path
    env.globals["url_for"] = lambda name, path: "http://docs.test/static/" + path
    return env


def _build_fixture_chains() -> list[dict]:
    items = [
        # Complete chain with v1+v2 revisions and exact repeat
        dc.build_mail_evidence(
            connection_id=7,
            provider="mailru_mail",
            uidvalidity=42,
            uid=1,
            message_id=1001,
            subject="Счёт № INV-2026-014 по сделке #4821 v1",
            content_hash="sha256:inv1",
            task_id=10,
            task_revision=1,
            run_id=101,
            step="messages.store_groups",
            run_effective_at="2026-12-28T09:00:00+00:00",
            href="/communications?thread_id=50",
        ),
        dc.build_mail_evidence(
            connection_id=7,
            provider="mailru_mail",
            uidvalidity=42,
            uid=1,
            message_id=1001,
            subject="Счёт № INV-2026-014 по сделке #4821 v1",
            content_hash="sha256:inv1",
            task_id=10,
            task_revision=1,
            run_id=104,
            step="messages.store_groups",
            run_effective_at="2026-12-28T09:30:00+00:00",
            href="/communications?thread_id=50",
        ),
        dc.build_mail_evidence(
            connection_id=7,
            provider="mailru_mail",
            uidvalidity=42,
            uid=2,
            message_id=1002,
            subject="Счёт № INV-2026-014 по сделке #4821 v2",
            content_hash="sha256:inv2",
            task_id=10,
            task_revision=1,
            run_id=105,
            step="messages.store_groups",
            run_effective_at="2026-12-28T10:00:00+00:00",
            href="/communications?thread_id=50",
        ),
        dc.build_crm_deal_evidence(
            connection_id=9,
            provider="bitrix24",
            preview_item={"external_id": "4821", "stage_id": "PREPAYMENT_INVOICE", "currency_id": "RUB"},
            task_id=11,
            task_revision=2,
            run_id=102,
            run_effective_at="2026-12-28T09:15:00+00:00",
        ),
        dc.build_disk_evidence(
            connection_id=12,
            provider="yandex_disk",
            object_id=501,
            observation=1,
            name="Акт_INV-2026-014_v1.pdf",
            task_id=12,
            task_revision=1,
            run_id=103,
            step="list_disk",
            binding="acts",
            run_effective_at="2026-12-28T09:20:00+00:00",
        ),
        dc.build_disk_evidence(
            connection_id=12,
            provider="yandex_disk",
            object_id=502,
            observation=1,
            name="Акт_INV-2026-014_v2.pdf",
            task_id=12,
            task_revision=1,
            run_id=106,
            step="list_disk",
            binding="acts",
            run_effective_at="2026-12-28T10:15:00+00:00",
        ),
        # Incomplete chain with explicit act gap
        dc.build_mail_evidence(
            connection_id=7,
            provider="mailru_mail",
            uidvalidity=42,
            uid=3,
            message_id=1003,
            subject="Счёт № INV-2025-014 по сделке #4822 v1",
            content_hash=None,
            task_id=10,
            task_revision=1,
            run_id=107,
            step="messages.store_groups",
            run_effective_at="2026-12-28T08:00:00+00:00",
        ),
        dc.build_crm_deal_evidence(
            connection_id=9,
            provider="bitrix24",
            preview_item={"external_id": "4822", "stage_id": "NEW", "currency_id": "RUB"},
            task_id=11,
            task_revision=2,
            run_id=108,
            run_effective_at="2026-12-28T08:10:00+00:00",
        ),
        # Ambiguous bare identifier matching both 2026-014 and 2025-014
        dc.build_disk_evidence(
            connection_id=12,
            provider="yandex_disk",
            object_id=601,
            observation=1,
            name="Акт № 014.pdf",
            task_id=12,
            task_revision=1,
            run_id=109,
            step="list_disk",
            binding="acts",
            run_effective_at="2026-12-28T10:30:00+00:00",
        ),
    ]
    return dc.project_document_chains([item for item in items if item is not None])


def _render_page(
    *,
    chains: list[dict],
    page: int = 1,
    page_size: int = 2,
    manual_rows: list[dict] | None = None,
    truncated: bool = False,
) -> str:
    env = _jinja_env()
    perms = NS(
        can=lambda *args: True,
        can_manage_workspace=lambda *a: False,
        can_open_chat=False,
        is_owner=False,
        is_superuser_role=False,
        workspace_role="owner",
    )
    return env.get_template("web/documents.html").render(
        section="documents",
        tab="",
        tenant=NS(id=1, name="ООО Тест", slug="test"),
        user=NS(id=42, username="operator", email="operator@example.invalid", has_admin_access=lambda: False),
        workspaces=[],
        memberships=[],
        unread_notifications=0,
        nav=[
            NS(key="dashboard", href="/web/", label="Дашборд", ready=True, icon="home"),
            NS(key="documents", href="/web/documents", label="Документы", ready=True, icon="file"),
        ],
        csrf="fixture-csrf",
        messages=[],
        flashes=[],
        request=NS(query_params={}),
        perms=perms,
        is_superuser=False,
        member_level=None,
        boundary="cloud",
        evidence_rows=manual_rows if manual_rows is not None else [evidence_row("document")],
        document_chains={
            **dc.paginate_chains(chains, page=page, page_size=page_size),
            "history_truncated": truncated,
            "history_limit": 200,
        },
        source_types=[],
        can_create_task=True,
        entry_result=None,
        entry_error=None,
    )


@pytest.mark.parametrize(
    "width,height,theme",
    [
        (1280, 800, "light"),
        (1280, 800, "dark"),
        (390, 844, "light"),
        (390, 844, "dark"),
    ],
)
def test_documents_chains_desktop_mobile_themes_pagination_and_manual_workflow(width, height, theme):
    """Real Documents HTML/CSS in Chromium across desktop/mobile and light/dark themes."""
    all_chains = _build_fixture_chains()
    assert len(all_chains) == 3
    unexpected_requests: list[str] = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "docs.test":
            route.abort()
            return
        if url.path == "/web/documents":
            qs = parse_qs(url.query)
            page_num = int(qs.get("page", ["1"])[0])
            size_num = int(qs.get("page_size", ["2"])[0])
            body = _render_page(chains=all_chains, page=page_num, page_size=size_num, truncated=True)
            route.fulfill(body=body, content_type="text/html; charset=utf-8")
            return
        if url.path.startswith("/static/") and url.path.endswith((".css", ".js")):
            asset = ROOT / "app" / url.path.lstrip("/")
            if asset.is_file():
                route.fulfill(path=asset)
                return
            route.abort()
            return
        unexpected_requests.append(route.request.url)
        route.fulfill(status=404)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport={"width": width, "height": height}, reduced_motion="reduce")
        page.set_default_timeout(5000)
        page.add_init_script(f"localStorage.setItem('theme', '{theme}')")
        page.route("**/*", serve)

        page.goto("http://docs.test/web/documents?boundary=cloud&page=1&page_size=2")

        # Verify theme applied properly
        is_dark = page.evaluate("() => document.documentElement.classList.contains('dark')")
        assert is_dark == (theme == "dark")

        # Verify transaction chains section, revisions, ambiguity, and pagination on page 1
        chains_section = page.locator("[data-p23-t10-chains]")
        expect(chains_section).to_be_visible()
        expect(chains_section.locator("tbody tr")).to_have_count(2)

        # Ambiguous row (latest run 109) and complete row (deal:4821, latest run 106) are on page 1
        ambig = chains_section.locator("[data-chain-ambiguous]")
        expect(ambig).to_be_visible()
        expect(ambig).to_contain_text("Неоднозначное совпадение")

        complete_row = chains_section.locator('tr[data-chain-key="deal:4821"]')
        expect(complete_row).to_be_visible()
        expect(complete_row.locator('[data-chain-slot="invoice"] li')).to_have_count(2)
        expect(complete_row.locator('[data-chain-slot="act"] li')).to_have_count(2)
        expect(complete_row).to_contain_text("v1")
        expect(complete_row).to_contain_text("v2")
        expect(complete_row).to_contain_text("Повторов: 2")

        # Pagination controls have accessible names and keyboard focus works
        pager = page.locator("[data-p23-t10-pagination]")
        expect(pager).to_be_visible()
        notice = chains_section.locator("[data-p23-t10-history-limit]")
        expect(notice).to_be_visible()
        expect(notice).to_contain_text("200 последних запусков")
        expect(pager.locator("[data-p23-t10-history-limit]")).to_have_count(0)
        next_link = pager.get_by_role("link", name="Следующая страница цепочек")
        expect(next_link).to_be_visible()
        next_link.focus()
        expect(next_link).to_be_focused()

        # Manual documents workflow remains visible and usable
        expect(page.locator("[data-evidence-catalog]")).to_be_visible()
        expect(page.locator("[data-p22-t92-entry-form]")).to_be_visible()
        expect(page.get_by_role("link", name="Управление документами")).to_be_visible()

        # Check zero broken horizontal overflow on mobile and desktop
        overflow = page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert overflow <= 1, f"Horizontal overflow detected at {width}x{height} ({theme}): {overflow}px"

        # Navigate to page 2 and verify incomplete chain with explicit act gap
        next_link.click()
        expect(page).to_have_url("http://docs.test/web/documents?boundary=cloud&page=2&page_size=2")
        expect(chains_section.locator("tbody tr")).to_have_count(1)
        gap_row = chains_section.locator('tr[data-chain-key="deal:4822"]')
        expect(gap_row).to_be_visible()
        expect(gap_row.locator('[data-chain-gap="act"]')).to_be_visible()
        expect(gap_row.locator('[data-chain-gap="act"]')).to_contain_text("Пробел")

        current_page_link = page.locator('[data-p23-t10-pagination] a[aria-current="page"]')
        expect(current_page_link).to_have_text("2")
        expect(notice).to_be_visible()

        overflow_p2 = page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert overflow_p2 <= 1, f"Horizontal overflow on page 2 at {width}x{height}: {overflow_p2}px"

        # Zero provider or unexpected network requests initiated from view
        assert unexpected_requests == []
        browser.close()


@pytest.mark.parametrize("width,height", [(1280, 800), (390, 844)])
def test_empty_connected_disk_state_renders_zero_rows_without_overflow(width, height):
    """Empty Documents page shows zero chains cleanly on desktop and mobile."""
    html = _render_page(chains=[], page=1, page_size=10, manual_rows=[])

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "docs.test":
            route.abort()
        elif url.path == "/web/documents":
            route.fulfill(body=html, content_type="text/html; charset=utf-8")
        elif url.path.startswith("/static/") and url.path.endswith((".css", ".js")):
            asset = ROOT / "app" / url.path.lstrip("/")
            route.fulfill(path=asset) if asset.is_file() else route.abort()
        else:
            route.fulfill(status=404)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport={"width": width, "height": height}, reduced_motion="reduce")
        page.set_default_timeout(5000)
        page.route("**/*", serve)
        page.goto("http://docs.test/web/documents?boundary=cloud")

        expect(page.locator("[data-p23-t10-chains-empty]")).to_be_visible()
        expect(page.locator("[data-p23-t10-history-limit]")).to_have_count(0)
        expect(page.locator("[data-p23-t10-chains] tbody tr")).to_have_count(0)
        overflow = page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert overflow <= 1, f"Empty state horizontal overflow at {width}x{height}: {overflow}px"
        browser.close()
