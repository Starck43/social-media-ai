"""Focused red-green tests for P22-T65 >cap media sample dedup (source-isolated)."""

from __future__ import annotations

import copy
import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from source_import_isolation import load_isolated_source

ROOT = Path(__file__).resolve().parents[2]


def _load_dep(name: str, path: str):
    filepath = ROOT / path
    spec = importlib.util.spec_from_file_location(name, filepath)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    if str(filepath.parent) not in sys.path:
        sys.path.insert(0, str(filepath.parent))
    spec.loader.exec_module(module)
    return module


coverage_fixtures = _load_dep("_dep_p22_t65_partial_cov", "tests/ai/test_partial_analysis_coverage.py")


def _post(identity: str, *, urls: list[str | None]) -> dict:
    return {
        "external_id": identity,
        "platform": "vk",
        "text": f"Long enough social post text for {identity}",
        "attachments": [{"type": "image", "url": url} for url in urls],
    }


class MediaSampleDedupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        f = coverage_fixtures.PartialCoverageTests()
        f.setUp()
        self.f = f
        self.module = f.module
        self.analyzer = f.analyzer
        self.dedup = f.dedup
        self.module.get_enum_value = lambda v: getattr(v, "db_value", v)
        utility = load_isolated_source("_p22_t65_attach_util", ROOT / "app/utils/content_attachments.py")
        self.classifier = load_isolated_source(
            "_p22_t65_classifier",
            ROOT / "app/services/ai/content_classifier.py",
            {
                "app.types.enums.llm_types": SimpleNamespace(MediaType=self.module.MediaType),
                "app.utils.content_attachments": utility,
            },
        )
        self.module.ContentClassifier = self.classifier.ContentClassifier
        for method in ("_analyze_text", "_analyze_images", "_analyze_videos"):
            setattr(self.analyzer, method, getattr(self.module.AIAnalyzer, method).__get__(self.analyzer))
        self.models = {media: SimpleNamespace(name=f"local-{media}") for media in ("text", "image", "video")}
        self.analyzer._get_llm_model = AsyncMock(side_effect=lambda scenario, media: self.models[media.db_value])
        self.client = SimpleNamespace(analyze=AsyncMock(side_effect=lambda *args, **kw: copy.deepcopy(f.good)))
        self.module.LLMClientFactory.create.return_value = self.client
        self.module.filter_by_context_receipts = AsyncMock(side_effect=self._filter_receipts)

    async def _filter_receipts(self, content, source_id, tenant_id, fingerprint, scenario_id=None):
        covered = set()
        for row in self.f.rows:
            covered.update((getattr(row, "summary_data", None) or {}).get("content_hashes") or [])
        fresh = [item for item in content if self.dedup.item_hash(item) not in covered]
        return fresh, {self.dedup.item_hash(item) for item in content} & covered

    async def analyze(self, content: list[dict], force: bool = False):
        return await self.analyzer.base_analyze_content(
            content, self.f.source, agent_scenario=self.f.scenario, force_reanalyze=force
        )

    async def test_single_post_over_media_sample_cap_retires_and_dedups_with_honest_note(self):
        eight_urls = [f"https://cdn.example.com/photo_{i}.jpg" for i in range(8)]
        post = _post("19149862_2367", urls=eight_urls)
        row = await self.analyze([post])
        self.assertIsNotNone(row)

        expected_hash = self.dedup.item_hash(post)
        self.assertIn(expected_hash, row.summary_data["content_hashes"])
        self.assertEqual(row.content_hash, self.dedup.batch_hash([post]))

        meta = row.summary_data["analysis_metadata"]
        self.assertNotIn("analysis_complete", meta)
        self.assertTrue(meta.get("media_sampled"))
        self.assertEqual(meta.get("media_urls_analyzed"), 6)
        self.assertEqual(meta.get("media_urls_total"), 8)

        # Repeat batch must deduplicate without calling any LLM again.
        remaining, existing = self.dedup._split([post], [row], self.f.source.id)
        self.assertEqual(remaining, [])
        self.assertIs(existing, row)
        calls_before = self.client.analyze.await_count
        await self.analyze([post])
        self.assertEqual(self.client.analyze.await_count, calls_before)

    async def test_multi_post_over_cap_retires_first_six_then_finishes_remaining_two(self):
        posts = [_post(f"p_{i}", urls=[f"https://cdn.example.com/p_{i}.jpg"]) for i in range(8)]
        row1 = await self.analyze(posts)
        self.assertIsNotNone(row1)

        covered = set(row1.summary_data["content_hashes"])
        self.assertEqual(covered, {self.dedup.item_hash(p) for p in posts[:6]})

        remaining, _ = self.dedup._split(posts, [row1], self.f.source.id)
        self.assertEqual(remaining, posts[6:])

        row2 = await self.analyze(remaining)
        self.assertIsNotNone(row2)
        all_covered = set(row2.summary_data["content_hashes"])
        self.assertEqual(all_covered, {self.dedup.item_hash(p) for p in posts})

    async def test_single_post_over_cap_with_failed_batch_remains_uncovered(self):
        eight_urls = [f"https://cdn.example.com/photo_{i}.jpg" for i in range(8)]
        post = _post("partial_fail", urls=eight_urls)
        call_idx = 0

        async def _side_effect(*args, **kwargs):
            nonlocal call_idx
            if kwargs.get("media_urls"):
                call_idx += 1
                if call_idx == 2:
                    return copy.deepcopy(self.f.failed)
            return copy.deepcopy(self.f.good)

        self.client.analyze.side_effect = _side_effect
        row = await self.analyze([post])
        self.assertIsNotNone(row)
        self.assertEqual(row.summary_data["content_hashes"], [])
        self.assertIsNone(row.content_hash)


if __name__ == "__main__":
    unittest.main()
