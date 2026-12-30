"""T101-safe retained VK receipts and rejection of retired execution.

Do not reinstate an AgentTask writer just to make the old positive harness
pass; canonical positive/revocation/replay coverage is in T04/T97/T98/T101.
"""

import unittest
from copy import deepcopy
from unittest.mock import AsyncMock

from tests.shared.vk_research_execution import ResearchHarness
from tests.shared.vk_research_journey import journey_plan


class ResearchJourneyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.h = ResearchHarness()

    def assert_no_effects(self):
        self.h.collect.assert_not_awaited()
        self.h.analyze.assert_not_awaited()
        self.h.aggregate.assert_not_awaited()
        self.h.summarize.assert_not_awaited()
        self.h.send.assert_not_awaited()
        self.assertEqual(self.h.checkpoints, [])

    async def test_retired_schedule_cannot_execute_even_with_admitted_snapshot(self):
        with self.assertRaisesRegex(self.h.retired, "retired_schedule_reference"):
            await self.h.pipeline.execute_task_pipeline(self.h.payload())
        self.h.load_task.assert_awaited_once_with(7)
        self.assert_no_effects()

    async def test_foreign_workspace_never_reaches_retired_stage(self):
        self.h.tenant_id = 4
        with self.assertRaisesRegex(PermissionError, "pipeline_task_unavailable"):
            await self.h.pipeline.execute_task_pipeline(self.h.payload())
        self.assert_no_effects()

    async def test_missing_or_boolean_claim_is_denied_before_loading_task(self):
        for field in ("agent_task_id", "job_id", "attempts", "_trusted_initiated_by_user_id"):
            with self.subTest(field=field):
                payload = self.h.payload()
                payload[field] = True
                with self.assertRaisesRegex(ValueError, "pipeline_job_identity_invalid"):
                    await self.h.pipeline.execute_task_pipeline(payload)
        self.h.load_task.assert_not_awaited()
        self.assert_no_effects()

    async def test_missing_snapshot_is_denied_before_loading_task(self):
        payload = self.h.payload()
        payload.pop("_effective_snapshot")
        with self.assertRaisesRegex(ValueError, "pipeline_admission_snapshot_missing"):
            await self.h.pipeline.execute_task_pipeline(payload)
        self.h.load_task.assert_not_awaited()
        self.assert_no_effects()

    async def test_prior_receipt_cannot_restore_retired_execution(self):
        checkpoint = self.h.pipeline._checkpoint_base(job_id=99, task_id=7, attempt=1)
        for stage in journey_plan()["pipeline"]["stages"]:
            checkpoint["stages"][stage] = {"state": "completed", "attempt": 1, "result": {}}
        with self.assertRaisesRegex(self.h.retired, "retired_schedule_reference"):
            await self.h.pipeline.execute_task_pipeline(self.h.payload(attempt=2, prior={"pipeline": checkpoint}))
        self.assert_no_effects()

    async def test_corrupt_checkpoint_is_refused(self):
        for mutation in ({"job_id": 100}, {"task_id": 8}, {"version": 2}, {"stages": {"send": {}}}):
            with self.subTest(mutation=mutation):
                checkpoint = self.h.pipeline._checkpoint_base(job_id=99, task_id=7, attempt=1)
                checkpoint.update(mutation)
                with self.assertRaises(self.h.pipeline.PipelineReviewRequired):
                    self.h.pipeline._valid_checkpoint(checkpoint, job_id=99, task_id=7)
        self.assert_no_effects()

    async def test_retained_stage_receipt_replay_does_not_repeat_operation(self):
        checkpoint = self.h.pipeline._checkpoint_base(job_id=99, task_id=7, attempt=1)
        operation = AsyncMock(return_value={"items": 2})
        _, result = await self.h.pipeline._stage(checkpoint, "collect", operation, attempt=1)
        checkpoints = deepcopy(self.h.checkpoints)
        _, replay = await self.h.pipeline._stage(checkpoint, "collect", operation, attempt=2)
        self.assertEqual(result, replay)
        self.assertEqual(checkpoints, self.h.checkpoints)
        operation.assert_awaited_once()

    async def test_interrupted_stage_is_review_required_not_replayed(self):
        checkpoint = self.h.pipeline._checkpoint_base(job_id=99, task_id=7, attempt=1)
        operation = AsyncMock(side_effect=TimeoutError("synthetic timeout"))
        with self.assertRaises(TimeoutError):
            await self.h.pipeline._stage(checkpoint, "collect", operation, attempt=1)
        self.assertEqual(self.h.checkpoints[-1]["stages"]["collect"]["state"], "started")
        with self.assertRaisesRegex(self.h.pipeline.PipelineReviewRequired, "pipeline_stage_outcome_requires_review"):
            await self.h.pipeline._stage(checkpoint, "collect", operation, attempt=2)
        self.assertEqual(self.h.checkpoints[-1]["stages"]["collect"]["state"], "review_required")
        operation.assert_awaited_once()

    async def test_coverage_receipts_preserve_zero_and_deduplicate_provenance(self):
        result = self.h.pipeline._safe_collection_result(
            {"items": 0, "new_items": 0, "per_source": [{"source_id": 11, "content_hashes": ["a" * 64] * 2}]}
        )
        self.assertEqual(result["counts"]["items"], 0)
        self.assertEqual(result["counts"]["new_items"], 0)
        self.assertEqual(result["per_source"][0]["content_hashes"], ["a" * 64])

    async def test_partial_preview_keeps_coverage_and_does_not_send(self):
        collection = self.h.pipeline._safe_collection_result(
            {"error": 1, "per_source": [{"source_id": 11, "collection": {"warnings": ["unsupported_category"]}}]}
        )
        analysis = self.h.pipeline._safe_analysis_result(
            {"analyzed": 0, "per_source": [{"source_id": 11, "raw_total": 3, "raw_processed": 2}]}
        )
        plan = self.h.snapshot["task_payload"]["task_plan"]
        result = await self.h.pipeline._generate_digest(
            self.h.task, plan, self.h.snapshot["task_payload"], [11], collection=collection, analysis=analysis
        )
        self.assertEqual(result["coverage_status"], "partial")
        self.assertIn("Collection was partial", result["preview_text"])
        self.assertIn("Analysis was partial", result["preview_text"])
        self.assertIn("unsupported_category", result["preview_text"])
        self.assertIn("https://vk.com/wall-100_1", result["preview_text"])
        self.assertEqual(result["delivered"], 0)
        self.assertEqual(result["analysis_count"], 0)
        self.h.send.assert_not_awaited()

    async def test_digest_dry_run_never_aggregates_summarizes_or_sends(self):
        payload = {**self.h.snapshot["task_payload"], "dry_run": True}
        result = await self.h.pipeline._generate_digest(
            self.h.task, payload["task_plan"], payload, [11], collection={}, analysis={}
        )
        self.assertFalse(result["generated"])
        self.h.aggregate.assert_not_awaited()
        self.h.summarize.assert_not_awaited()
        self.h.send.assert_not_awaited()

    async def test_reader_redacts_diagnostics_and_obeys_preview_permission(self):
        raw = {
            "pipeline": {
                "stages": {
                    "collect": {"state": "completed", "result": {"error": "PRIVATE_PROVIDER_DETAIL", "items": 2}},
                    "digest": {
                        "state": "completed",
                        "result": {"generated": True, "delivered": 0, "preview_text": "Synthetic preview"},
                    },
                }
            }
        }
        hidden = self.h.results._pipeline_outcome(raw, can_view_preview=False)
        visible = self.h.results._pipeline_outcome(raw, can_view_preview=True)
        self.assertNotIn("PRIVATE_PROVIDER_DETAIL", repr(hidden))
        self.assertNotIn("preview_text", hidden["stages"]["digest"])
        self.assertIn("preview_text", visible["stages"]["digest"])
        self.assertEqual(visible["stages"]["digest"]["delivered"], 0)


if __name__ == "__main__":
    unittest.main()
