"""DB-free unit tests for P23-T10 document chains projection and `/documents` route."""

from __future__ import annotations

import types
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from app.services.knowledge import document_chains as dc
from tests.shared.evidence_fixtures import evidence_row, workspace_double
from tests.source_import_isolation import load_isolated_source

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
    env.globals["static_v"] = lambda path: "http://fixture.test/static/" + path
    env.globals["url_for"] = lambda name, path: "http://fixture.test/static/" + path
    return env


def _base_context() -> dict:
    perms = NS(
        can=lambda *args: True,
        can_manage_workspace=lambda *a: False,
        can_open_chat=False,
        is_owner=False,
        is_superuser_role=False,
        workspace_role="viewer",
    )
    return {
        "section": "documents",
        "tab": "",
        "tenant": NS(id=1, name="ООО Тест", slug="test"),
        "user": NS(id=42, username="operator", email="operator@example.invalid", has_admin_access=lambda: False),
        "workspaces": [],
        "memberships": [],
        "unread_notifications": 0,
        "nav": [
            NS(key="dashboard", href="/web/", label="Дашборд", ready=True, icon="home"),
            NS(key="documents", href="/web/documents", label="Документы", ready=True, icon="file"),
        ],
        "csrf": "fixture-csrf",
        "messages": [],
        "flashes": [],
        "request": NS(query_params={}),
        "perms": perms,
        "is_superuser": False,
        "member_level": None,
        "boundary": "cloud",
        "evidence_rows": [],
        "source_types": [],
        "can_create_task": True,
        "entry_result": None,
        "entry_error": None,
    }


def _synthetic_chain_evidence():
    """One synthetic transaction spanning mail invoice, CRM deal, and cloud act across runs."""
    mail_v1 = dc.build_mail_evidence(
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
        task_title="Проверка почтовых счетов",
        run_effective_at="2026-12-28T09:00:00+00:00",
        href="/communications?thread_id=50",
    )
    crm_deal = dc.build_crm_deal_evidence(
        connection_id=9,
        provider="bitrix24",
        preview_item={
            "external_id": "4821",
            "action": "active_deal",
            "stage_id": "PREPAYMENT_INVOICE",
            "currency_id": "RUB",
            "is_closed": False,
        },
        task_id=11,
        task_revision=2,
        run_id=102,
        task_title="Сверка сделок Bitrix24",
        run_effective_at="2026-12-28T09:15:00+00:00",
    )
    disk_act_v1 = dc.build_disk_evidence(
        connection_id=12,
        provider="yandex_disk",
        object_id=501,
        observation=1,
        name="Акт_INV-2026-014_v1.pdf",
        kind="file",
        lifecycle_state="present",
        task_id=12,
        task_revision=1,
        run_id=103,
        step="list_disk",
        binding="acts_folder",
        task_title="Сканирование закрывающих актов",
        run_effective_at="2026-12-28T09:30:00+00:00",
    )
    assert mail_v1 is not None and crm_deal is not None and disk_act_v1 is not None
    return mail_v1, crm_deal, disk_act_v1


def test_connected_disk_alone_produces_zero_rows():
    """Connecting a disk or having zero agent evidence produces zero chains."""
    chains = dc.project_document_chains([])
    assert chains == []
    paged = dc.paginate_chains(chains, page=1, page_size=10)
    assert paged["items"] == []
    assert paged["total_items"] == 0
    assert paged["total_pages"] == 0
    assert paged["has_prev"] is False
    assert paged["has_next"] is False


def test_reconciles_mail_invoice_crm_deal_and_cloud_act_across_runs():
    """Mail invoice, CRM deal, and cloud act from unrelated runs reconcile into one complete row."""
    mail_v1, crm_deal, disk_act_v1 = _synthetic_chain_evidence()
    chains = dc.project_document_chains([mail_v1, crm_deal, disk_act_v1])
    assert len(chains) == 1
    chain = chains[0]
    assert chain["status"] == "complete"
    assert chain["ambiguous"] is False
    assert chain["missing_documents"] == []
    assert chain["relationship_kind"] == "document_evidence"
    assert chain["process_dependencies_used"] is False
    assert chain["chain_key"] == "deal:4821"
    assert len(chain["slots"]["invoice"]) == 1
    assert len(chain["slots"]["deal"]) == 1
    assert len(chain["slots"]["act"]) == 1

    inv = chain["slots"]["invoice"][0]
    assert inv["known_version"] == "v1"
    assert inv["task_id"] == 10 and inv["run_id"] == 101
    assert inv["provider"] == "mailru_mail"

    deal = chain["slots"]["deal"][0]
    assert deal["task_id"] == 11 and deal["run_id"] == 102
    assert deal["stage_id"] == "PREPAYMENT_INVOICE"
    assert deal["currency_id"] == "RUB"

    act = chain["slots"]["act"][0]
    assert act["known_version"] == "v1"
    assert act["observation_number"] == 1
    assert act["task_id"] == 12 and act["run_id"] == 103
    assert {r["run_id"] for r in chain["runs"]} == {101, 102, 103}


def test_deduplicates_exact_repeats_and_retains_distinct_revisions():
    """Exact repeats collapse into one item with repeat_count; distinct revisions stay visible."""
    mail_v1, crm_deal, disk_act_v1 = _synthetic_chain_evidence()
    mail_v1_repeat = dc.build_mail_evidence(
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
        run_effective_at="2026-12-28T10:00:00+00:00",
    )
    mail_v2 = dc.build_mail_evidence(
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
        run_effective_at="2026-12-28T11:00:00+00:00",
    )
    disk_act_v1_repeat = dc.build_disk_evidence(
        connection_id=12,
        provider="yandex_disk",
        object_id=501,
        observation=1,
        name="Акт_INV-2026-014_v1.pdf",
        task_id=12,
        task_revision=1,
        run_id=106,
        step="list_disk",
        binding="acts_folder",
        run_effective_at="2026-12-28T11:15:00+00:00",
    )
    disk_act_v2 = dc.build_disk_evidence(
        connection_id=12,
        provider="yandex_disk",
        object_id=502,
        observation=1,
        name="Акт_INV-2026-014_v2.pdf",
        task_id=12,
        task_revision=1,
        run_id=107,
        step="list_disk",
        binding="acts_folder",
        run_effective_at="2026-12-28T11:30:00+00:00",
    )
    assert all(x is not None for x in (mail_v1_repeat, mail_v2, disk_act_v1_repeat, disk_act_v2))

    chains = dc.project_document_chains(
        [mail_v1, crm_deal, disk_act_v1, mail_v1_repeat, mail_v2, disk_act_v1_repeat, disk_act_v2]
    )
    assert len(chains) == 1
    chain = chains[0]
    invoices = chain["slots"]["invoice"]
    acts = chain["slots"]["act"]
    assert [item["known_version"] for item in invoices] == ["v1", "v2"]
    assert invoices[0]["repeat_count"] == 2
    assert {r["run_id"] for r in invoices[0]["runs"]} == {101, 104}
    assert invoices[1]["repeat_count"] == 1

    assert [item["known_version"] for item in acts] == ["v1", "v2"]
    assert acts[0]["repeat_count"] == 2
    assert {r["run_id"] for r in acts[0]["runs"]} == {103, 106}
    assert acts[1]["repeat_count"] == 1


def test_ambiguous_matches_are_flagged_and_never_silently_merged():
    """Bare ambiguous identifiers, multi-deal subjects, and cross-connection deal collisions flag explicitly."""
    mail_a = dc.build_mail_evidence(
        connection_id=7,
        provider="mailru_mail",
        uidvalidity=42,
        uid=1,
        message_id=101,
        subject="Счёт № INV-2026-014 по сделке #4821 v1",
        content_hash=None,
        task_id=10,
        task_revision=1,
        run_id=201,
        step="messages.store_groups",
    )
    mail_b = dc.build_mail_evidence(
        connection_id=7,
        provider="mailru_mail",
        uidvalidity=42,
        uid=2,
        message_id=102,
        subject="Счёт № INV-2025-014 по сделке #4822 v1",
        content_hash=None,
        task_id=10,
        task_revision=1,
        run_id=202,
        step="messages.store_groups",
    )
    ambiguous_act = dc.build_disk_evidence(
        connection_id=12,
        provider="yandex_disk",
        object_id=601,
        observation=1,
        name="Акт № 014.pdf",
        task_id=12,
        task_revision=1,
        run_id=203,
        step="list_disk",
        binding="acts",
    )
    conflicting_mail = dc.build_mail_evidence(
        connection_id=7,
        provider="mailru_mail",
        uidvalidity=42,
        uid=3,
        message_id=103,
        subject="Счёт по сделке #4821 или #4822",
        content_hash=None,
        task_id=10,
        task_revision=1,
        run_id=204,
        step="messages.store_groups",
    )
    assert all(x is not None for x in (mail_a, mail_b, ambiguous_act, conflicting_mail))

    chains = dc.project_document_chains([mail_a, mail_b, ambiguous_act, conflicting_mail])
    # 2 clean chains (4821, 4822) + 2 explicitly flagged ambiguous rows; never merged!
    assert len(chains) == 4
    clean = [c for c in chains if not c["ambiguous"]]
    flagged = [c for c in chains if c["ambiguous"]]
    assert {c["chain_key"] for c in clean} == {"deal:4821", "deal:4822"}
    assert all(c["slots"]["act"] == [] for c in clean)
    assert len(flagged) == 2
    assert all(c["status"] == "ambiguous" for c in flagged)
    act_flagged = next(c for c in flagged if c["slots"]["act"])
    assert "multiple_candidate_chains" in act_flagged["ambiguity_reasons"]
    assert {cand["chain_key"] for cand in act_flagged["candidate_chains"]} == {"deal:4821", "deal:4822"}

    # Cross-connection CRM deal collision (R-16): same external_id on 2 connections never merges!
    crm_conn1 = dc.build_crm_deal_evidence(
        connection_id=9,
        provider="bitrix24",
        preview_item={"external_id": "777", "stage_id": "NEW"},
        task_id=20,
        task_revision=1,
        run_id=301,
    )
    crm_conn2 = dc.build_crm_deal_evidence(
        connection_id=19,
        provider="bitrix24",
        preview_item={"external_id": "777", "stage_id": "WON"},
        task_id=21,
        task_revision=1,
        run_id=302,
    )
    mail_ambig_deal = dc.build_mail_evidence(
        connection_id=7,
        provider="mailru_mail",
        uidvalidity=42,
        uid=9,
        message_id=109,
        subject="Счёт по сделке #777",
        content_hash=None,
        task_id=22,
        task_revision=1,
        run_id=303,
        step="messages.store_groups",
    )
    collision_chains = dc.project_document_chains([crm_conn1, crm_conn2, mail_ambig_deal])
    assert len(collision_chains) == 3
    assert sum(1 for c in collision_chains if c["ambiguous"]) == 1
    assert {c["chain_key"] for c in collision_chains if not c["ambiguous"]} == {
        "crm_deal:9:777",
        "crm_deal:19:777",
    }


def test_missing_expected_documents_shown_as_explicit_gaps_without_inventing_records():
    """Missing slots appear in missing_documents while the slot list remains empty."""
    mail_v1, crm_deal, _ = _synthetic_chain_evidence()
    chains = dc.project_document_chains([mail_v1, crm_deal])
    assert len(chains) == 1
    chain = chains[0]
    assert chain["status"] == "incomplete"
    assert chain["slots"]["act"] == []
    assert chain["missing_documents"] == [
        {"role": "act", "label": "Акт (облачный диск)", "reason": "not_observed_in_results"}
    ]


def test_process_dependencies_remain_distinct_from_document_relationships():
    """Unrelated documents across tasks never merge; matching documents across independent tasks do."""
    inv_tx_a = dc.build_mail_evidence(
        connection_id=7,
        provider="mailru_mail",
        uidvalidity=42,
        uid=10,
        message_id=201,
        subject="Счёт INV-2026-100 по сделке #1001 v1",
        content_hash=None,
        task_id=30,
        task_revision=1,
        run_id=401,
        step="messages.store_groups",
    )
    act_tx_b = dc.build_disk_evidence(
        connection_id=12,
        provider="yandex_disk",
        object_id=701,
        observation=1,
        name="Акт_ACT-2026-999_v1.pdf",
        task_id=31,
        task_revision=1,
        run_id=402,
        step="list_disk",
        binding="acts",
    )
    chains = dc.project_document_chains([inv_tx_a, act_tx_b])
    assert len(chains) == 2
    assert all(c["relationship_kind"] == "document_evidence" for c in chains)
    assert all(c["process_dependencies_used"] is False for c in chains)


def test_rejects_opaque_uid_observation_number_and_crm_count_alone():
    """Opaque UIDs, opaque file observations, deleted files, and bare CRM counts produce zero rows."""
    # Opaque mail subjects / empty subjects
    assert (
        dc.build_mail_evidence(
            connection_id=7,
            provider="mailru_mail",
            uidvalidity=42,
            uid=1,
            message_id=None,
            subject="",
            content_hash=None,
            task_id=1,
            task_revision=1,
            run_id=1,
            step="mail.read_headers",
        )
        is None
    )
    assert (
        dc.build_mail_evidence(
            connection_id=7,
            provider="mailru_mail",
            uidvalidity=42,
            uid=2,
            message_id=5,
            subject="Еженедельный созвон команды",
            content_hash=None,
            task_id=1,
            task_revision=1,
            run_id=1,
            step="mail.read_headers",
        )
        is None
    )

    # Opaque disk observation, directory, or deleted/missing lifecycle
    assert (
        dc.build_disk_evidence(
            connection_id=12,
            provider="yandex_disk",
            object_id=50,
            observation=3,
            name="file-001.bin",
            task_id=2,
            task_revision=1,
            run_id=2,
            step="list_disk",
        )
        is None
    )
    assert (
        dc.build_disk_evidence(
            connection_id=12,
            provider="yandex_disk",
            object_id=51,
            observation=1,
            name="Акт_INV-2026-014_v1.pdf",
            lifecycle_state="missing",
            task_id=2,
            task_revision=1,
            run_id=2,
            step="list_disk",
        )
        is None
    )
    assert (
        dc.build_disk_evidence(
            connection_id=12,
            provider="yandex_disk",
            object_id=52,
            observation=1,
            name="Акт_INV-2026-014",
            kind="dir",
            task_id=2,
            task_revision=1,
            run_id=2,
            step="list_disk",
        )
        is None
    )

    # CRM summary / count alone without preview_items external_id, or non-deal contacts
    count_only_result = {
        "run_id": 500,
        "items": [
            {"kind": "crm_summary", "entity_kind": "deal", "total_read": 12},
            {
                "kind": "crm_connection_result",
                "connection_id": 9,
                "provider": "bitrix24",
                "entity_kind": "deal",
                "status": "done",
                "count": 12,
                "preview_items": [],
            },
            {
                "kind": "crm_connection_result",
                "connection_id": 9,
                "provider": "bitrix24",
                "entity_kind": "contact",
                "status": "done",
                "count": 3,
                "preview_items": [{"external_id": "55", "action": "upcoming_birthday"}],
            },
            {
                "kind": "crm_connection_result",
                "connection_id": 10,
                "provider": "bitrix24",
                "entity_kind": "deal",
                "status": "unavailable",
                "count": 1,
                "preview_items": [{"external_id": "4821", "action": "active_deal"}],
            },
        ],
        "crm": {
            "summary": {"kind": "crm_summary", "entity_kind": "deal", "total_read": 12},
            "connections": [
                {
                    "kind": "crm_connection_result",
                    "connection_id": 9,
                    "provider": "bitrix24",
                    "entity_kind": "deal",
                    "status": "done",
                    "count": 12,
                    "preview_items": [],
                }
            ],
        },
    }
    assert dc.extract_crm_evidence_from_result(count_only_result, task_id=50, task_revision=1, run_id=500) == []


def test_pagination_bounds_and_slices():
    """Server-side pagination slices deterministically and clamps out-of-range pages."""
    items = [
        dc.build_crm_deal_evidence(
            connection_id=9,
            provider="bitrix24",
            preview_item={"external_id": str(1000 + i), "stage_id": "NEW"},
            task_id=10,
            task_revision=1,
            run_id=100 + i,
            run_effective_at=f"2026-12-28T10:{i:02d}:00+00:00",
        )
        for i in range(23)
    ]
    chains = dc.project_document_chains(items)
    assert len(chains) == 23

    p1 = dc.paginate_chains(chains, page=1, page_size=10)
    assert (p1["page"], p1["total_pages"], p1["start_index"], p1["end_index"]) == (1, 3, 1, 10)
    assert len(p1["items"]) == 10 and p1["has_prev"] is False and p1["has_next"] is True

    p2 = dc.paginate_chains(chains, page=2, page_size=10)
    assert (p2["page"], p2["start_index"], p2["end_index"]) == (2, 11, 20)
    assert p2["has_prev"] is True and p2["has_next"] is True and p2["prev_page"] == 1 and p2["next_page"] == 3

    p3 = dc.paginate_chains(chains, page=99, page_size=10)
    assert p3["page"] == 3 and len(p3["items"]) == 3 and p3["has_next"] is False


@pytest.mark.asyncio
async def test_documents_route_renders_chains_pagination_and_preserves_manual_workflows():
    """`/documents` passes paginated chains + manual rows, never triggers runs or provider fetches."""
    mail_v1, crm_deal, disk_act_v1 = _synthetic_chain_evidence()
    projected = dc.project_document_chains([mail_v1, crm_deal, disk_act_v1])

    calls: list[dict] = []

    async def fake_chains_page(*, boundary="cloud", page=1, page_size=10):
        calls.append({"boundary": boundary, "page": page, "page_size": page_size})
        return dc.paginate_chains(projected, page=page, page_size=page_size)

    fake_dc = types.ModuleType("app.services.knowledge.document_chains")
    fake_dc.document_chains_page = fake_chains_page

    rendered: list[tuple[str, dict]] = []
    fake_deps = types.ModuleType("app.web.deps")
    fake_deps.ensure_csrf = lambda req, tok: True
    fake_deps.perms_can = lambda req, model, action: True
    fake_deps.render = lambda req, tpl, **extra: (
        rendered.append((tpl, extra)) or NS(template=tpl, context=extra, status_code=200)
    )

    docs_web = load_isolated_source(
        "_p23_t10_web_documents",
        ROOT / "app/web/documents.py",
        {
            "app.services.knowledge.workspace": workspace_double(),
            "app.services.knowledge.document_chains": fake_dc,
            "app.web.deps": fake_deps,
        },
    )

    req = NS(state=NS(web_user=NS(id=42)))
    resp = await docs_web.documents_page(req, boundary="cloud", page=2, page_size=5)
    assert resp.status_code == 200
    assert calls == [{"boundary": "cloud", "page": 2, "page_size": 5}]
    tpl, ctx = rendered[-1]
    assert tpl == "web/documents.html"
    assert ctx["evidence_rows"] == [evidence_row("document")]
    assert len(ctx["document_chains"]["items"]) == 1
    assert ctx["document_chains"]["items"][0]["chain_key"] == "deal:4821"

    # StrictUndefined rendering with both chains and manual documents preserved
    env = _jinja_env()
    html = env.get_template("web/documents.html").render(
        **{
            **_base_context(),
            "evidence_rows": ctx["evidence_rows"],
            "document_chains": ctx["document_chains"],
        }
    )
    assert "data-p23-t10-chains" in html
    assert "Сделка #4821" in html
    assert "INV-2026-014" in html
    assert "Акт_INV-2026-014_v1.pdf" in html
    assert "Stored test evidence" in html
    assert "/web/documents/manage?boundary=cloud" in html
    assert "data-p22-t92-entry-form" in html

    # StrictUndefined rendering when chains are empty (revoked / zero evidence)
    empty_html = env.get_template("web/documents.html").render(
        **{
            **_base_context(),
            "evidence_rows": [],
            "document_chains": dc.paginate_chains([], page=1, page_size=10),
        }
    )
    assert "data-p23-t10-chains-empty" in empty_html
    assert "Сделка #4821" not in empty_html
    # No provider fetch or run-launch form inside the document chains section
    chains_start = html.index("data-p23-t10-chains")
    chains_end = html.index("</section>", chains_start)
    chains_markup = html[chains_start:chains_end]
    assert "<form" not in chains_markup
    assert "admit" not in chains_markup
    assert "refresh" not in chains_markup


@pytest.mark.asyncio
async def test_revoked_access_cross_tenant_and_expired_runs_fail_closed(monkeypatch):
    """Fail-closed behavior on PermissionError, expired runs, and revoked source results."""

    async def denied_load(**kwargs):
        raise PermissionError("document_chains_denied")

    monkeypatch.setattr(dc, "load_document_chains", denied_load)
    suppressed = await dc.document_chains_page(boundary="cloud", page=1, page_size=10)
    assert suppressed["items"] == []
    assert suppressed["total_items"] == 0
    assert suppressed["history_truncated"] is False

    # Expired / pruned run yields zero evidence without touching DB
    expired_items = await dc._collect_run_evidence(
        session=None,
        tenant_id=1,
        actor_id=42,
        task_id=10,
        task_title="Pruned task",
        run_id=999,
        run_revision=1,
        run_effective_at=None,
        result={"run_id": 999, "items": [], "sources": [], "expired": True},
        allowed_boundaries=("cloud",),
    )
    assert expired_items == []

    # Revoked provenance (empty sources/groups/files + empty crm) suppresses all details
    revoked_items = await dc._collect_run_evidence(
        session=None,
        tenant_id=1,
        actor_id=42,
        task_id=10,
        task_title="Revoked task",
        run_id=998,
        run_revision=1,
        run_effective_at=None,
        result={
            "run_id": 998,
            "items": [],
            "sources": [],
            "provenance": {"task_id": 10, "revision": 1, "run_id": 998, "sources": [], "groups": [], "files": []},
            "crm": {"summary": None, "connections": []},
        },
        allowed_boundaries=("cloud",),
    )
    assert revoked_items == []


@pytest.mark.asyncio
@pytest.mark.parametrize("eligible", [1, 199, 200, 201])
async def test_load_document_chains_without_session_opens_async_session(monkeypatch, eligible):
    """Regression: load_document_chains(session=None) opens async_session_maker cleanly without self."""
    import app.core.database as db_mod
    import app.core.permissions as perm_mod
    import app.services.planner.canonical_tasks as canonical_mod
    import app.services.task_run_admission as admission_mod

    lifecycle: list[str] = []

    class _FakeExecResult:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    run_ids = list(range(701, 701 - eligible, -1))
    requested = []

    class _FakeSession:
        async def __aenter__(self):
            lifecycle.append("enter")
            return self

        async def __aexit__(self, exc_type, exc, tb):
            lifecycle.append("exit")
            return False

        async def execute(self, stmt):
            lifecycle.append("execute")
            return _FakeExecResult([NS(id=55, title_encrypted="CRM сверка")])

        async def scalars(self, stmt):
            lifecycle.append("scalars")
            sql = str(stmt.compile(compile_kwargs={"literal_binds": True}))
            assert "LIMIT 201" in sql
            projection = sql.split("FROM", 1)[0]
            assert "admitted_inputs_encrypted" not in projection and "result" not in projection
            return _FakeExecResult([NS(id=i, task_id=55, revision=2, effective_at=None) for i in run_ids])

    async def fake_actor(session, action):
        assert isinstance(session, _FakeSession)
        return (1, 42, "owner")

    async def fake_results(run_id, *, include_provenance=False, session=None):
        requested.append(run_id)
        assert include_provenance is True and isinstance(session, _FakeSession)
        if run_id != 701:
            return {"run_id": run_id, "items": [], "sources": [], "expired": True}
        return {
            "run_id": 701,
            "items": [],
            "sources": [],
            "provenance": {"task_id": 55, "revision": 2, "run_id": 701, "sources": [], "groups": [], "files": []},
            "crm": {
                "summary": {"kind": "crm_summary", "entity_kind": "deal", "total_read": 1},
                "connections": [
                    {
                        "kind": "crm_connection_result",
                        "connection_id": 9,
                        "provider": "bitrix24",
                        "entity_kind": "deal",
                        "status": "done",
                        "count": 1,
                        "preview_items": [{"external_id": "4821", "stage_id": "NEW", "currency_id": "RUB"}],
                    }
                ],
            },
        }

    monkeypatch.setattr(db_mod, "async_session_maker", lambda: _FakeSession())
    monkeypatch.setattr(canonical_mod.task_service, "_actor", fake_actor)
    monkeypatch.setattr(canonical_mod.task_service, "action_allowed", lambda identity, action: True)
    monkeypatch.setattr(perm_mod, "get_current_user", lambda: NS(id=42))
    monkeypatch.setattr(perm_mod, "has_permission", lambda user, model, action: True)
    monkeypatch.setattr(admission_mod.task_run_service, "results", fake_results)

    result = await dc.load_document_chains(boundary="cloud", page=1, page_size=10)
    assert lifecycle == ["enter", "execute", "scalars", "exit"]
    assert requested == run_ids[:200]
    assert result["history_truncated"] is (eligible > 200)
    assert result["has_next"] is False
    assert result["total_items"] == 1
    assert result["items"][0]["chain_key"] == "deal:4821"
    assert result["items"][0]["slots"]["deal"][0]["task_title"] == "CRM сверка"


@pytest.mark.parametrize("manual_rows", [[], [evidence_row("document")]])
@pytest.mark.parametrize("truncated", [False, True])
def test_history_notice_on_empty_visible_results(manual_rows, truncated):
    page = dc.paginate_chains([])
    page.update(history_truncated=truncated, history_limit=200)
    html = (
        _jinja_env()
        .get_template("web/documents.html")
        .render(**{**_base_context(), "document_chains": page, "evidence_rows": manual_rows})
    )
    assert html.count("data-p23-t10-history-limit") == int(truncated)
    assert ("200 последних запусков" in html) is truncated
    assert "data-p23-t10-pagination" not in html
