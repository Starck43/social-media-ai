"""Verify the bounded, deterministic comparison of authorized instruction snapshots."""

import pytest

from app.services.task_execution_plans import revision_comparison


def _definition(prompt, *, scenario_id=11, status="old"):
    return {
        "plan": {
            "steps": [{"scenario_id": scenario_id, "operation": "example", "parameters": {"secret": status}}],
            "bindings": [{"selection": {"resource_id": status}}],
        },
        "methodology": {
            "scenarios": {
                str(scenario_id): {
                    "base_prompt": prompt,
                    "scope": {"connection": status},
                    "summary_prompt": f"NOT_FOR_DISPLAY:{status}",
                }
            }
        },
        "revision_meta": {"diff_tags": ["ignore copied rollback tags"]},
    }


def test_comparison_uses_adjacent_content_and_projects_only_instruction_text():
    previous = _definition("Old line")
    current = _definition("<script>new line</script>", status="new")
    comparison = revision_comparison(3, previous, current)
    assert comparison == {
        "previous": 3,
        "tags": ["промпт", "направления", "источники", "параметры сбора"],
        "changes": [{"label": "Текст инструкции", "before": "Old line", "after": "<script>new line</script>"}],
    }
    # The service returns plain text. The consumer must render it through Jinja autoescape.
    assert "NOT_FOR_DISPLAY" not in repr(comparison)
    assert "secret" not in repr(comparison)


def test_comparison_bounds_text_but_keeps_late_change_visible():
    prefix = "A" * 2800
    before = _definition(prefix + " OLD " + "B" * 2800)
    after = _definition(prefix + " NEW " + "B" * 2800)
    change = revision_comparison(7, before, after)["changes"][0]
    assert len(change["before"]) <= 1800 and len(change["after"]) <= 1800
    assert " OLD " in change["before"] and " NEW " in change["after"]


@pytest.mark.parametrize("old,new", [(None, {}), ({}, None), ([], {}), ({}, {"plan": {"steps": 5}})])
def test_comparison_unavailable_for_unreadable_or_first_revision(old, new):
    assert revision_comparison(3, old, new) is None


def test_comparison_marks_replaced_scenario_and_handles_unchanged_text():
    before = _definition("Same")
    after = _definition("Same", scenario_id=12)
    assert revision_comparison(4, before, after) == {"previous": 4, "tags": ["сценарий"], "changes": []}


def _social_plan(*, platform, sources, comments, engagement, phrases, match, city, end, limit):
    return {
        "version": 1,
        "platforms": [platform],
        "source_scope": "selected",
        "source_ids": sources,
        "window": {"type": "fixed", "start": "2026-12-01", "end": end},
        "collection": {
            "version": 1,
            "content_types": ["posts", "comments"] if comments else ["posts"],
            "engagement_types": engagement,
            "queries": phrases,
            "queries_match": match,
            "discovery": {"city": {"name": city, "id": 777777}},
            "limit": limit,
        },
        "vk_access": {"token": "SENSITIVE_TOKEN"},
        "trigger": {"type": "once"},
    }


def test_comparison_enumerates_collection_settings_without_leaking_bound_identities():
    old, new = _definition("Same"), _definition("Same")
    old["plan"]["social_plan"] = _social_plan(
        platform="vk",
        sources=[123456],
        comments=False,
        engagement=[],
        phrases=["парк"],
        match="any",
        city="Уфа",
        end="2026-12-06",
        limit=20,
    )
    new["plan"]["social_plan"] = _social_plan(
        platform="telegram",
        sources=[654321],
        comments=True,
        engagement=["likes"],
        phrases=["парк", "бег"],
        match="all",
        city="Омск",
        end="2026-12-12",
        limit=40,
    )
    new["methodology"]["scenarios"]["11"]["name"] = "Новости <города>"
    comparison = revision_comparison(8, old, new)
    changes = {row["label"]: (row["before"], row["after"]) for row in comparison["changes"]}
    assert comparison["scenario_name"] == "Новости <города>"
    assert changes == {
        "Платформы": ("ВКонтакте", "Telegram"),
        "Типы контента": ("Публикации", "Публикации, Комментарии"),
        "Данные вовлечённости при сборе": ("—", "Лайки (участники)"),
        "Поисковые фразы": ("парк", "парк\nбег"),
        "Совпадение фраз": ("Любая из фраз", "Все фразы"),
        "Город поиска (VK)": ("Уфа", "Омск"),
        "Дата окончания": ("2026-12-06", "2026-12-12"),
        "Лимит сбора": ("20", "40"),
        "Выбранные источники": ("Всего: 1 · Убрано: 1", "Всего: 1 · Добавлено: 1"),
    }
    for secret in ("123456", "654321", "777777", "SENSITIVE_TOKEN", "vk_access"):
        assert secret not in repr(comparison)


def test_comparison_ignores_nested_or_unknown_values_and_caps_user_facing_text():
    old, new = _definition("Same"), _definition("Same")
    new["methodology"]["scenarios"]["11"]["name"] = "Д" * 250
    new["plan"]["social_plan"] = {
        "platforms": ["BOGUS_PROVIDER", {"token": "SECRET"}],
        "source_scope": ["SECRET"],
        "source_ids": [{"token": "SECRET"}],
        "window": {"start": "bad-date!!", "end": "1969-13-31", "days": True},
        "collection": {"queries": ["я" * 200] * 5 + ["SECRET"], "city": {"name": {"pin": "SECRET"}}},
    }
    comparison = revision_comparison(9, old, new)
    assert len(comparison["scenario_name"]) == 120
    assert [row["label"] for row in comparison["changes"]] == ["Поисковые фразы"]
    assert [len(line) for line in comparison["changes"][0]["after"].splitlines()] == [120] * 5
    assert "SECRET" not in repr(comparison)
    assert "BOGUS_PROVIDER" not in repr(comparison)


def test_comparison_supports_flat_legacy_collection_window_and_limit():
    old, new = _definition("Same"), _definition("Same")
    old["plan"]["steps"].insert(0, {"operation": "social.collect", "window": {"type": "rolling", "days": 7}})
    new["plan"]["steps"].insert(
        0,
        {
            "operation": "social.collect",
            "window": {"type": "rolling", "days": 14},
            "max_items": 40,
            "bindings": ["PRIVATE_BINDING"],
        },
    )
    comparison = revision_comparison(10, old, new)
    assert "параметры сбора" in comparison["tags"]
    assert comparison["changes"] == [
        {"label": "Число дней", "before": "7", "after": "14"},
        {"label": "Лимит сбора", "before": "100", "after": "40"},
    ]
    assert "PRIVATE_BINDING" not in repr(comparison)


def test_comparison_projects_only_typed_social_read_parameters_without_social_plan():
    old, new = _definition("Same"), _definition("Same")
    for definition, city in ((old, "Уфа"), (new, "Омск")):
        collection = _social_plan(
            platform="vk",
            sources=[123456],
            comments=True,
            engagement=["reposts"],
            phrases=["Новости"],
            match="any",
            city=city,
            end="2026-12-05",
            limit=30,
        )["collection"]
        definition["plan"]["steps"].insert(
            0,
            {
                "operation": "social.collect",
                "parameters": {
                    "window": {"type": "rolling", "days": 7},
                    "collection": collection,
                    "goal": "PRIVATE_STEP_GOAL",
                },
            },
        )
    comparison = revision_comparison(11, old, new)
    assert comparison["changes"] == [{"label": "Город поиска (VK)", "before": "Уфа", "after": "Омск"}]
    assert "777777" not in repr(comparison)
    assert "PRIVATE_STEP_GOAL" not in repr(comparison)
