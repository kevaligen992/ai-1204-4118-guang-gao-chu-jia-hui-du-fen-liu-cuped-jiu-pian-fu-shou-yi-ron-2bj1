"""Unit tests for M5 negative_lift_breaker (includes TRAP-44 OOD spend outlier rejection)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from cuped_gatekeeper.core.ramp_wal_db import BreakerThresholdError, RampWalDatabase
from cuped_gatekeeper.covariate_preperiod_fit.contracts import (
    AuctionObservation,
    PreperiodCovariateSpec,
)
from cuped_gatekeeper.cuped_variance_reducer.contracts import CupedEvalRequest
from cuped_gatekeeper.cuped_variance_reducer.service import CupedVarianceReducerService
from cuped_gatekeeper.negative_lift_breaker.contracts import BreakerPolicy
from cuped_gatekeeper.negative_lift_breaker.service import NegativeLiftBreakerService


class TestNegativeLiftBreaker(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = RampWalDatabase(Path(self._tmp.name) / "breaker.sqlite3")
        self.cuped = CupedVarianceReducerService(self.db)
        self.breaker = NegativeLiftBreakerService()
        self.sample_dir = Path(__file__).resolve().parents[1] / "sample_data"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _eval_fixture(self, data: dict) -> tuple:
        req = CupedEvalRequest(
            experiment_id=data["experiment_id"],
            covariate_spec=PreperiodCovariateSpec(**data["covariate_spec"]),
            preperiod_observations=tuple(AuctionObservation(**r) for r in data["preperiod_observations"]),
            experiment_observations=tuple(AuctionObservation(**r) for r in data["experiment_observations"]),
        )
        cuped_res = self.cuped.evaluate(req)
        return self.breaker.evaluate(cuped_res)

    def test_genuine_negative_lift_triggers_rollback_and_freeze(self) -> None:
        """Significant negative revenue/eCPM lift fires ROLLBACK and requests ramp freeze."""
        data = json.loads((self.sample_dir / "negative_lift_rollback.json").read_text(encoding="utf-8"))
        decision, ci = self._eval_fixture(data)
        self.assertEqual(decision.action, "ROLLBACK")
        self.assertTrue(decision.should_rollback)
        self.assertTrue(decision.should_freeze_ramps)
        self.assertLess(decision.calibrated_relative_lift, -0.05)
        self.assertTrue(ci.is_valid)
        assert ci.ci_upper_relative is not None
        self.assertLess(ci.ci_upper_relative, 0.0)

    def test_positive_lift_produces_promote_decision(self) -> None:
        """Statistically positive CUPED lift approves PROMOTE without freezing ramps."""
        data = json.loads((self.sample_dir / "normal_bidding_cuped.json").read_text(encoding="utf-8"))
        decision, ci = self._eval_fixture(data)
        self.assertEqual(decision.action, "PROMOTE")
        self.assertFalse(decision.should_rollback)
        self.assertFalse(decision.should_freeze_ramps)
        self.assertTrue(ci.is_valid)

    def test_ood_extreme_spend_outlier_quarantined_prevents_false_rollback_trap_44(self) -> None:
        """TRAP-44: Single 9.5e7 spend / -9.5e4 glitch is quarantined so clean positive lift promotes."""
        degraded = json.loads((self.sample_dir / "degraded_bidding_fixture.json").read_text(encoding="utf-8"))
        ood_exp = degraded["ood_spike_experiment"]
        decision, ci = self._eval_fixture(ood_exp)
        self.assertEqual(decision.outlier_audit.quarantined_count, 1)
        self.assertIn("exp_ood_glitch_spend_999", decision.outlier_audit.quarantined_entity_ids)
        self.assertEqual(decision.action, "PROMOTE")
        self.assertFalse(decision.should_rollback)
        self.assertTrue(ci.is_valid)

    def test_excessive_ood_corruption_triggers_quarantine_ood_freeze(self) -> None:
        """When OOD corruption exceeds max_ood_quarantine_ratio, breaker emits QUARANTINE_OOD."""
        data = json.loads((self.sample_dir / "normal_bidding_cuped.json").read_text(encoding="utf-8"))
        corrupted = dict(data)
        obs_list = [dict(r) for r in data["experiment_observations"]]
        for i in range(12):
            obs_list[i]["spend"] = 5000000.0
        corrupted["experiment_observations"] = obs_list
        decision, _ = self._eval_fixture(corrupted)
        self.assertEqual(decision.action, "QUARANTINE_OOD")
        self.assertTrue(decision.outlier_audit.excessive_corruption)
        self.assertTrue(decision.should_freeze_ramps)
        self.assertFalse(decision.should_rollback)

    def test_invalid_breaker_policy_and_empty_arm_hold(self) -> None:
        """Invalid policy thresholds raise BreakerThresholdError; degraded CI holds rollout."""
        with self.assertRaises(BreakerThresholdError):
            BreakerPolicy(min_negative_lift_trigger=0.05).validate()

        data = json.loads((self.sample_dir / "normal_bidding_cuped.json").read_text(encoding="utf-8"))
        ctrl_only = [r for r in data["experiment_observations"] if r["arm"] == "control"]
        reduced = dict(data)
        reduced["experiment_observations"] = ctrl_only
        decision, ci = self._eval_fixture(reduced)
        self.assertFalse(ci.is_valid)
        self.assertEqual(decision.action, "HOLD")
        self.assertFalse(decision.should_rollback)


if __name__ == "__main__":
    unittest.main()
