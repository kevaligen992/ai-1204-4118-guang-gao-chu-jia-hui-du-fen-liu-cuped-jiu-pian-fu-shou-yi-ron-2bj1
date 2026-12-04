"""Unit tests for M1 canary_ramp_scheduler (includes TRAP-25 overlap detection)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cuped_gatekeeper.canary_ramp_scheduler.contracts import RampPlanSpec, RampWindow
from cuped_gatekeeper.canary_ramp_scheduler.service import CanaryRampSchedulerService
from cuped_gatekeeper.core.ramp_wal_db import RampOverlapError, RampWalDatabase


class TestCanaryRampScheduler(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = RampWalDatabase(Path(self._tmp.name) / "scheduler.sqlite3")
        self.svc = CanaryRampSchedulerService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_schedule_adjacent_half_open_windows_succeeds(self) -> None:
        """Adjacent [t0, t1) and [t1, t2) windows do not overlap and persist cleanly."""
        plan = RampPlanSpec(
            experiment_id="exp_adj_01",
            strategy_family="ocpx_bid",
            windows=(
                RampWindow("w1", "exp_adj_01", "ocpx_bid", "CANARY_1", 1.0, 1000, 2000),
                RampWindow("w2", "exp_adj_01", "ocpx_bid", "CANARY_5", 5.0, 2000, 5000),
            ),
        )
        decision = self.svc.schedule_plan(plan)
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.scheduled_window_ids, ("w1", "w2"))
        self.assertEqual(decision.total_duration_seconds, 4000)
        self.assertEqual(len(self.svc.list_windows(experiment_id="exp_adj_01")), 2)

    def test_reject_overlapping_effective_windows_trap_25(self) -> None:
        """TRAP-25: Reject both intra-plan and cross-plan overlapping windows in same strategy family."""
        intra_overlap = RampPlanSpec(
            experiment_id="exp_ov_01",
            strategy_family="ocpx_bid",
            windows=(
                RampWindow("w_a", "exp_ov_01", "ocpx_bid", "CANARY_1", 1.0, 1000, 3000),
                RampWindow("w_b", "exp_ov_01", "ocpx_bid", "CANARY_5", 5.0, 2500, 5000),
            ),
        )
        with self.assertRaises(RampOverlapError) as ctx:
            self.svc.schedule_plan(intra_overlap)
        self.assertGreaterEqual(ctx.exception.details["conflict_count"], 1)

        valid_plan = RampPlanSpec(
            experiment_id="exp_ov_02",
            strategy_family="ocpx_bid",
            windows=(RampWindow("w_valid", "exp_ov_02", "ocpx_bid", "CANARY_5", 5.0, 4000, 8000),),
        )
        self.svc.schedule_plan(valid_plan)

        cross_plan = RampPlanSpec(
            experiment_id="exp_ov_03",
            strategy_family="ocpx_bid",
            windows=(RampWindow("w_conflict", "exp_ov_03", "ocpx_bid", "CANARY_5", 5.0, 7000, 9000),),
        )
        with self.assertRaises(RampOverlapError):
            self.svc.schedule_plan(cross_plan)

    def test_different_strategy_families_may_share_time_window(self) -> None:
        """Disjoint bidding strategy families are isolated and allowed to run concurrently."""
        plan_a = RampPlanSpec(
            experiment_id="exp_fam_a",
            strategy_family="ocpx_pacing",
            windows=(RampWindow("wa", "exp_fam_a", "ocpx_pacing", "CANARY_5", 5.0, 1000, 5000),),
        )
        plan_b = RampPlanSpec(
            experiment_id="exp_fam_b",
            strategy_family="reserve_floor",
            windows=(RampWindow("wb", "exp_fam_b", "reserve_floor", "CANARY_5", 5.0, 1000, 5000),),
        )
        self.assertTrue(self.svc.schedule_plan(plan_a).accepted)
        self.assertTrue(self.svc.schedule_plan(plan_b).accepted)

    def test_reject_regressive_or_excessive_traffic_jump(self) -> None:
        """Ramp progression guard rejects traffic regression and unsafe step jumps."""
        regressive = RampPlanSpec(
            experiment_id="exp_reg",
            strategy_family="pacing",
            windows=(
                RampWindow("w1", "exp_reg", "pacing", "CANARY_20", 20.0, 1000, 2000),
                RampWindow("w2", "exp_reg", "pacing", "CANARY_5", 5.0, 2000, 3000),
            ),
        )
        with self.assertRaises(ValueError):
            self.svc.schedule_plan(regressive)

        huge_jump = RampPlanSpec(
            experiment_id="exp_jump",
            strategy_family="pacing",
            windows=(
                RampWindow("w1", "exp_jump", "pacing", "CANARY_1", 1.0, 1000, 2000),
                RampWindow("w2", "exp_jump", "pacing", "FULL", 80.0, 2000, 3000),
            ),
            max_single_step_pct_jump=45.0,
        )
        with self.assertRaises(ValueError):
            self.svc.schedule_plan(huge_jump)

    def test_deterministic_salted_traffic_bucketing(self) -> None:
        """Identical request keys map deterministically to identical bucket and arm."""
        plan = RampPlanSpec(
            experiment_id="exp_hash_01",
            strategy_family="bid_cap",
            windows=(RampWindow("wh1", "exp_hash_01", "bid_cap", "CANARY_20", 20.0, 1000, 5000),),
        )
        self.svc.schedule_plan(plan)
        alloc_1 = self.svc.allocate_request("exp_hash_01", "req_user_4118", now_ts=2500)
        alloc_2 = self.svc.allocate_request("exp_hash_01", "req_user_4118", now_ts=2500)
        self.assertEqual(alloc_1, alloc_2)
        self.assertEqual(alloc_1.active_window_id, "wh1")
        outside = self.svc.allocate_request("exp_hash_01", "req_user_4118", now_ts=6000)
        self.assertIsNone(outside.active_window_id)
        self.assertEqual(outside.arm, "control")

    def test_freeze_experiment_ramps_disables_active_windows(self) -> None:
        """Freezing ramps marks ACTIVE windows FROZEN and allows non-overlapping reschedule."""
        plan = RampPlanSpec(
            experiment_id="exp_frz_01",
            strategy_family="bid_cap",
            windows=(
                RampWindow("wf1", "exp_frz_01", "bid_cap", "CANARY_5", 5.0, 1000, 3000),
                RampWindow("wf2", "exp_frz_01", "bid_cap", "CANARY_20", 20.0, 3000, 6000),
            ),
        )
        self.svc.schedule_plan(plan)
        rec = self.svc.freeze_experiment_ramps("exp_frz_01", reason="negative_lift_rollback")
        self.assertEqual(rec.frozen_count, 2)
        self.assertEqual(self.svc.list_windows(experiment_id="exp_frz_01", active_only=True), [])
        alloc = self.svc.allocate_request("exp_frz_01", "req_99", now_ts=2000)
        self.assertIsNone(alloc.active_window_id)
        self.assertEqual(alloc.arm, "control")


if __name__ == "__main__":
    unittest.main()
