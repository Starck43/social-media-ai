"""Focused DB-exempt tests for P23-T52 inline source citations & strict grounded mode."""

from __future__ import annotations

import unittest
from pathlib import Path

from app.services.citations import (
    STRICT_GROUNDED_PROMPT_PREFIX,
    apply_strict_grounded_prefix,
    build_source_refs,
    extract_cited_indices,
    inject_inline_citation_buttons_html,
    parse_strict_grounded_flag,
    safe_citation_url,
    source_refs_from_evidence_context,
    source_refs_from_task_result,
    strip_strict_grounded_prefix,
)

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


class TestP23T52Citations(unittest.TestCase):
    def test_build_source_refs_filters_cross_workspace_and_boundary(self) -> None:
        items = [
            {
                "tenant_id": 10,
                "source_type": "telegram",
                "title": "Канал конкурента",
                "author": "@rival",
                "timestamp": "2026-04-12T09:15:00Z",
                "boundary": "cloud",
                "excerpt": "Снизили цены на 12% с понедельника.",
                "open_url": "https://t.me/rival/42",
            },
            {
                "tenant_id": 99,  # another workspace — must never leak
                "source_type": "email",
                "title": "Чужое письмо",
                "boundary": "cloud",
                "excerpt": "Секрет другого клиента",
                "open_url": "https://example.org/secret",
            },
            {
                "tenant_id": 10,
                "source_type": "local_gateway",
                "title": "Локальный прайс",
                "boundary": "local_only",
                "excerpt": "Скидка VIP 20%",
                "open_url": "/web/documents/5",
            },
        ]

        cloud_refs = build_source_refs(items, tenant_id=10, allowed_boundaries=("cloud",))
        self.assertEqual(len(cloud_refs), 1)
        self.assertEqual(cloud_refs[0]["index"], 1)
        self.assertEqual(cloud_refs[0]["source_type"], "telegram")
        self.assertEqual(cloud_refs[0]["title"], "Канал конкурента")
        self.assertEqual(cloud_refs[0]["author"], "@rival")
        self.assertEqual(cloud_refs[0]["boundary"], "cloud")
        self.assertEqual(cloud_refs[0]["open_url"], "https://t.me/rival/42")

        all_boundary_refs = build_source_refs(items, tenant_id=10)
        self.assertEqual(len(all_boundary_refs), 2)
        self.assertEqual([r["boundary"] for r in all_boundary_refs], ["cloud", "local_only"])
        self.assertTrue(all("Чужое письмо" not in r["title"] for r in all_boundary_refs))

    def test_revoked_source_fallback_never_leaks_excerpt_or_url(self) -> None:
        items = [
            {
                "tenant_id": 7,
                "source_type": "yandex_disk",
                "title": "Секретный договор.docx",
                "author": "Юрист",
                "boundary": "cloud",
                "excerpt": "Конфиденциальные условия оплаты",
                "open_url": "https://disk.yandex.ru/i/secret123",
                "revoked": True,
            }
        ]
        # Default omits revoked records completely.
        self.assertEqual(build_source_refs(items, tenant_id=7), [])

        # Placeholder mode emits a safe non-leaking fallback.
        refs = build_source_refs(items, tenant_id=7, include_revoked_placeholders=True)
        self.assertEqual(len(refs), 1)
        ref = refs[0]
        self.assertTrue(ref["revoked"])
        self.assertIsNone(ref["open_url"])
        self.assertNotIn("Секретный", ref["title"])
        self.assertNotIn("Конфиденциальные", ref["excerpt"])
        self.assertEqual(ref["author"], "")

    def test_empty_source_refs_backward_compatible(self) -> None:
        self.assertEqual(build_source_refs(None), [])
        self.assertEqual(build_source_refs([]), [])
        self.assertEqual(source_refs_from_evidence_context(None), [])
        self.assertEqual(source_refs_from_task_result("digest", {}), [])
        html = "<p>Обычный ответ без ссылок [1].</p>"
        self.assertEqual(inject_inline_citation_buttons_html(html, []), html)

    def test_safe_citation_url_blocks_dangerous_schemes_and_private_hosts(self) -> None:
        self.assertEqual(safe_citation_url("https://example.org/doc?a=1"), "https://example.org/doc?a=1")
        self.assertEqual(safe_citation_url("/web/documents/42"), "/web/documents/42")
        for bad in (
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "vbscript:msgbox(1)",
            "//evil.example/phish",
            "/etc/passwd",
            "http://127.0.0.1:8000/internal",
            "http://localhost/admin",
            "https://user:pass@example.org/",
            "https://example.org/\nSet-Cookie: a=1",
        ):
            self.assertIsNone(safe_citation_url(bad), f"Expected blocked URL: {bad}")

    def test_strict_grounded_flag_and_prefix_handling(self) -> None:
        for truthy in ("1", "true", "YES", "on", True):
            self.assertTrue(parse_strict_grounded_flag(truthy))
        for falsy in ("0", "false", "", None, "no", False):
            self.assertFalse(parse_strict_grounded_flag(falsy))

        prefixed = apply_strict_grounded_prefix("Сделай сводку", strict_grounded=True)
        self.assertTrue(prefixed.startswith(STRICT_GROUNDED_PROMPT_PREFIX))
        self.assertEqual(strip_strict_grounded_prefix(prefixed), "Сделай сводку")

        # Never wrap slash commands or pending confirmations.
        self.assertEqual(
            apply_strict_grounded_prefix("/help", strict_grounded=True, is_slash_command=True),
            "/help",
        )
        self.assertEqual(
            apply_strict_grounded_prefix("да", strict_grounded=True, pending_confirmation=True),
            "да",
        )

    def test_inject_inline_citation_buttons_html_skips_code_and_escapes_titles(self) -> None:
        refs = build_source_refs(
            [
                {
                    "source_type": "telegram",
                    "title": 'Отчёт <script>alert("xss")</script>',
                    "excerpt": "Рост на 15%",
                    "open_url": "https://example.org/post/1",
                }
            ]
        )
        rendered = '<p>Рост составил 15% [1], а не [99]. Код: <code>arr[1]</code> и <a href="https://example.org">ref [1]</a>.</p>'
        out = inject_inline_citation_buttons_html(rendered, refs)
        self.assertIn('class="ui-citation-pin"', out)
        self.assertIn('data-citation-index="1"', out)
        self.assertIn("<code>arr[1]</code>", out)
        self.assertIn('<a href="https://example.org">ref [1]</a>', out)
        self.assertIn("а не [99]", out)
        self.assertNotIn("<script>", out)
        self.assertEqual(extract_cited_indices("Факт [1] и [99] и [1]", {1}), [1])

    def test_source_refs_from_task_result_digest_and_web(self) -> None:
        digest_item = {
            "raw_posts": [
                {
                    "tenant_id": 5,
                    "source_type": "telegram",
                    "source_name": "Новости рынка",
                    "author_name": "Редакция",
                    "published_at": "2026-04-12T08:00:00Z",
                    "text": "Вышел квартальный отчёт по рынку.",
                    "original_url": "https://example.org/news/1",
                }
            ]
        }
        digest_refs = source_refs_from_task_result("digest", digest_item, tenant_id=5)
        self.assertEqual(len(digest_refs), 1)
        self.assertEqual(digest_refs[0]["title"], "Новости рынка")
        self.assertEqual(digest_refs[0]["open_url"], "https://example.org/news/1")

        web_item = {
            "citations": [
                {"index": 1, "title": "Официальный сайт", "url": "https://example.org/page", "excerpt": "Тариф 990 ₽"}
            ]
        }
        web_refs = source_refs_from_task_result("web", web_item)
        self.assertEqual(len(web_refs), 1)
        self.assertEqual(web_refs[0]["source_type"], "web")
        self.assertEqual(web_refs[0]["excerpt"], "Тариф 990 ₽")

    def test_templates_and_css_expose_custom_components_and_dock_expansion(self) -> None:
        chat_tpl = (ROOT / "app/web/templates/web/chat.html").read_text("utf-8")
        ws_tpl = (ROOT / "app/web/templates/web/_chat_workspace.html").read_text("utf-8")
        dock_tpl = (ROOT / "app/web/templates/web/_chat_dock.html").read_text("utf-8")
        answer_tpl = (ROOT / "app/web/templates/web/_result_answer.html").read_text("utf-8")
        shell_css = (ROOT / "app/static/css/shell.css").read_text("utf-8")

        self.assertIn("switch_toggle('strict_grounded', 'Только по источникам'", chat_tpl)
        self.assertIn("switch_toggle('strict_grounded', 'Только по источникам'", dock_tpl)
        self.assertIn("data-source-inspector", ws_tpl)
        self.assertIn("data-dock-source-inspector", dock_tpl)
        self.assertIn("data-answer-source-inspector", answer_tpl)
        self.assertIn("dialog.chat-dock-drawer.is-inspector-open", shell_css)


if __name__ == "__main__":
    unittest.main()
