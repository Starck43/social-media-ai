"""Focused unit tests for P23-T53: Morning Brief synthesis, Workspace & Personal Memory RBAC/isolation, and HITL inline-edit audit."""

from __future__ import annotations

import asyncio
import types
import unittest

from app.services.workspace.memory import (
    can_manage_personal_memory,
    can_manage_team_memory,
    can_view_memory,
    format_memory_prompt_blocks,
    normalize_rule_text,
    validate_category,
    validate_visibility,
)
from app.services.workspace.morning_brief import (
    recent_inline_draft_audits,
    record_inline_draft_edit,
    safe_brief_href,
    synthesize_morning_brief,
)


class _FakePerms:
    def __init__(self, *, is_owner=False, role="member", grants=None, can_open_chat=True):
        self.is_owner = is_owner
        self.workspace_role = role
        self._grants = set(grants or ())
        self.can_open_chat = can_open_chat

    def can(self, resource: str, action: str) -> bool:
        return (resource, action) in self._grants


class _FakeRow:
    def __init__(self, *, id, tenant_id, visibility, owner_user_id, category, rule_text, is_active=True):
        self.id = id
        self.tenant_id = tenant_id
        self.visibility = visibility
        self.owner_user_id = owner_user_id
        self.category = category
        self.rule_text = rule_text
        self.is_active = is_active
        self.created_by_user_id = owner_user_id
        self.updated_by_user_id = owner_user_id


class _FakeExecuteResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _FakeSession:
    def __init__(self, store: list[_FakeRow], lookup_row: _FakeRow | None = None):
        self._store = store
        self._lookup_row = lookup_row
        self.deleted = []
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def add(self, obj):
        obj.id = len(self._store) + 1
        self._store.append(obj)

    async def execute(self, stmt):
        return _FakeExecuteResult([self._lookup_row] if self._lookup_row is not None else [])

    async def delete(self, obj):
        self.deleted.append(obj)

    async def commit(self):
        self.committed = True

    async def refresh(self, obj):
        return None


class P23T53MorningBriefAndMemoryTests(unittest.TestCase):
    def test_memory_validation_and_sanitization(self):
        self.assertEqual(validate_visibility("TEAM"), "team")
        self.assertEqual(validate_visibility("personal"), "personal")
        with self.assertRaises(ValueError):
            validate_visibility("public")

        self.assertEqual(validate_category("finance"), "finance")
        with self.assertRaises(ValueError):
            validate_category("unknown")

        self.assertEqual(normalize_rule_text("  Счета > 300k\x00   согласовать  "), "Счета > 300k согласовать")
        with self.assertRaises(ValueError):
            normalize_rule_text("   ")
        with self.assertRaises(ValueError):
            normalize_rule_text("x" * 501)

    def test_memory_rbac_separation(self):
        owner = _FakePerms(is_owner=True, role="owner")
        manager = _FakePerms(role="manager", grants={("agent.memory", "view"), ("agent.memory", "update")})
        member = _FakePerms(role="member", grants={("agent.memory", "view")})

        self.assertTrue(can_manage_team_memory(owner))
        self.assertTrue(can_manage_team_memory(manager))
        self.assertFalse(can_manage_team_memory(member))

        self.assertTrue(can_view_memory(member))
        self.assertTrue(can_manage_personal_memory(42, member))
        self.assertFalse(can_manage_personal_memory(None, member))

    def test_personal_memory_cannot_be_modified_or_deleted_by_teammate_or_owner(self):
        from app.services.workspace.memory import delete_memory_rule, update_memory_rule

        alice_personal = _FakeRow(
            id=11,
            tenant_id=5,
            visibility="personal",
            owner_user_id=101,
            category="style",
            rule_text="Начинай мой бриф со счетов",
        )
        owner = _FakePerms(is_owner=True, role="owner")
        store = [alice_personal]

        res_update = asyncio.run(
            update_memory_rule(
                5,
                202,  # owner is user 202, NOT Alice (101)
                11,
                rule_text="Attempt hijack",
                perms=owner,
                session_factory=lambda: _FakeSession(store, lookup_row=alice_personal),
            )
        )
        self.assertIsNone(res_update)

        res_delete = asyncio.run(
            delete_memory_rule(
                5,
                202,
                11,
                perms=owner,
                session_factory=lambda: _FakeSession(store, lookup_row=alice_personal),
            )
        )
        self.assertFalse(res_delete)

    def test_team_memory_blocks_non_manager_write(self):
        from app.services.workspace.memory import create_memory_rule

        member = _FakePerms(role="member", grants={("agent.memory", "view")})
        with self.assertRaises(PermissionError):
            asyncio.run(
                create_memory_rule(
                    5,
                    101,
                    visibility="team",
                    category="finance",
                    rule_text="Несанкционированное правило команды",
                    perms=member,
                    session_factory=lambda: _FakeSession([]),
                )
            )

    def test_format_memory_prompt_blocks_separates_team_and_personal_and_skips_inactive(self):
        blocks = format_memory_prompt_blocks(
            team_rules=[
                {"category": "finance", "category_label": "Финансы и лимиты", "rule_text": "Лимит 300 000 ₽", "is_active": True},
                {"category": "general", "category_label": "Общее", "rule_text": "Выключено", "is_active": False},
            ],
            personal_rules=[
                {"category": "style", "category_label": "Формат сводок", "rule_text": "Кратко в 3 пунктах", "is_active": True},
            ],
        )
        self.assertEqual(len(blocks), 2)
        self.assertIn("Командная память пространства", blocks[0])
        self.assertIn("Лимит 300 000 ₽", blocks[0])
        self.assertNotIn("Выключено", blocks[0])
        self.assertIn("Личная память участника", blocks[1])
        self.assertIn("Кратко в 3 пунктах", blocks[1])

    def test_morning_brief_synthesis_respects_authorization_and_caps_at_three(self):
        snapshot = {
            "by_key": {
                "decisions": {
                    "status": "ok",
                    "items": [
                        {
                            "id": 1,
                            "item_key": "decision:1",
                            "title": "Отправить претензию по счёту №418",
                            "summary": "Повышение цены на 12% без уведомления",
                            "preview": "Добрый день! Просим перевыставить счёт №418.",
                            "href": "/web/commands/1",
                            "approve_url": "/commands/1/approve",
                            "payload_hash": "abc123",
                            "hash_field": "expected_payload_hash",
                        }
                    ],
                },
                "awaiting_reply": {
                    "status": "denied",  # denied section must NOT appear in brief!
                    "items": [{"id": 99, "title": "Секретное письмо", "sender_name": "Секрет"}],
                },
                "today_plan": {
                    "status": "ok",
                    "meta": {
                        "agenda": {
                            "overdue": [
                                {"id": 10, "item_key": "plan:task:10", "title": "Сверить прайс", "deadline_label": "Вчера", "href": "/web/tasks/10"},
                            ],
                            "today": [
                                {"id": 11, "item_key": "plan:task:11", "title": "Созвон с закупками", "deadline_label": "14:00", "href": "/web/tasks/11"},
                                {"id": 12, "item_key": "plan:task:12", "title": "Четвёртая задача", "deadline_label": "17:00", "href": "/web/tasks/12"},
                            ],
                        }
                    },
                },
            }
        }
        brief = synthesize_morning_brief(
            snapshot,
            team_rules=[{"category": "finance", "rule_text": "Счета > 300 000 ₽ согласует финдиректор", "is_active": True}],
            personal_rules=[],
        )
        self.assertTrue(brief["has_priorities"])
        self.assertEqual(len(brief["priorities"]), 3)
        self.assertEqual(brief["priorities"][0]["action_kind"], "decision")
        self.assertIn("300 000", brief["priorities"][0]["memory_hint"])
        titles = [p["title"] for p in brief["priorities"]]
        self.assertNotIn("Ответить: Секрет", titles)

    def test_safe_brief_href_blocks_javascript_and_data_urls(self):
        self.assertEqual(safe_brief_href("javascript:alert(1)"), "/web/")
        self.assertEqual(safe_brief_href("data:text/html,evil"), "/web/")
        self.assertEqual(safe_brief_href("//evil.example/x"), "/web/")
        self.assertEqual(safe_brief_href("/web/tasks/12"), "/web/tasks/12")
        self.assertEqual(safe_brief_href("https://example.com/doc"), "https://example.com/doc")

    def test_hitl_inline_draft_edit_audit_records_diff_without_executing(self):
        audit = record_inline_draft_edit(
            tenant_id=7,
            actor_user_id=55,
            item_key="decision:418",
            original_draft="Просим перевыставить счёт №418.",
            edited_draft="Просим перевыставить счёт №418 до 16:00 сегодня.",
        )
        self.assertTrue(audit["changed"])
        self.assertNotEqual(audit["original_sha256"], audit["edited_sha256"])
        self.assertIn("до 16:00", audit["diff"])
        self.assertGreaterEqual(len(recent_inline_draft_audits(7, 55)), 1)


if __name__ == "__main__":
    unittest.main()
