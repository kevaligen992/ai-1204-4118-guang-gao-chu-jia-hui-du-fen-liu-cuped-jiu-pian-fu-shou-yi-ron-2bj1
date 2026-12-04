"""Unit tests for M4 bootstrap_ci_engine (includes TRAP-43 empty-arm & zero-sample safety)."""

from __future__ import annotations

import unittest

from cuped_gatekeeper.bootstrap_ci_engine.contracts import BootstrapConfig, StratifiedArmSample
from cuped_gatekeeper.bootstrap_ci_engine.service import BootstrapCIEngineService


class TestBootstrapCIEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = BootstrapConfig(iterations=300, confidence_level=0.95, seed=4118, min_arm_samples=6)
        self.svc = BootstrapCIEngineService(default_config=self.cfg)

    def _build_samples(self, lift: float = 12.0) -> list[StratifiedArmSample]:
        samples: list[StratifiedArmSample] = []
        strata = ("feed", "search", "splash")
        for i in range(18):
            st = strata[i % 3]
            base = 100.0 + (i % 6) * 2.0 + (10.0 if st == "search" else 0.0)
            samples.append(StratifiedArmSample(stratum=st, arm="control", value=base))
            samples.append(StratifiedArmSample(stratum=st, arm="treatment", value=base + lift))
        return samples

    def test_positive_lift_produces_strictly_positive_ci(self) -> None:
        """Clear positive lift across strata yields valid CI with lower bound > 0."""
        res = self.svc.evaluate_samples(self._build_samples(lift=15.0))
        self.assertTrue(res.is_valid)
        self.assertEqual(res.status, "OK")
        self.assertIsNotNone(res.ci_lower_relative)
        self.assertIsNotNone(res.ci_upper_relative)
        assert res.ci_lower_relative is not None and res.ci_upper_relative is not None
        self.assertGreater(res.ci_lower_relative, 0.05)
        self.assertLess(res.ci_lower_relative, res.ci_upper_relative)
        self.assertEqual(len(res.strata), 3)

    def test_seeded_bootstrap_is_bit_reproducible(self) -> None:
        """Repeated evaluations with identical seed produce bit-identical CI bounds."""
        samples = self._build_samples(lift=-8.5)
        self.assertTrue(self.svc.verify_reproducibility(samples, config=self.cfg))
        r1 = self.svc.evaluate_samples(samples)
        r2 = self.svc.evaluate_samples(samples)
        self.assertEqual(r1.ci_lower_relative, r2.ci_lower_relative)
        self.assertEqual(r1.ci_upper_relative, r2.ci_upper_relative)

    def test_empty_treatment_arm_and_zero_samples_safe_handling_trap_43(self) -> None:
        """TRAP-43: Empty treatment arm and zero-sample payloads return structured degraded results."""
        empty_res = self.svc.evaluate_samples([])
        self.assertFalse(empty_res.is_valid)
        self.assertEqual(empty_res.status, "DEGRADED_ZERO_SAMPLES")
        self.assertIsNone(empty_res.ci_lower_relative)

        control_only = [
            StratifiedArmSample(stratum="feed", arm="control", value=110.0 + i)
            for i in range(10)
        ]
        degraded = self.svc.evaluate_samples(control_only)
        self.assertFalse(degraded.is_valid)
        self.assertEqual(degraded.status, "DEGRADED_EMPTY_ARM")
        self.assertEqual(degraded.control_count, 10)
        self.assertEqual(degraded.treatment_count, 0)
        self.assertIn("empty_treatment_arm", degraded.warning_reason)

    def test_unpaired_stratum_is_skipped_while_paired_strata_compute(self) -> None:
        """A stratum lacking treatment samples is flagged SKIPPED_MISSING_ARM without crashing."""
        samples = self._build_samples(lift=9.0)
        samples.append(StratifiedArmSample(stratum="orphan_slot", arm="control", value=220.0))
        res = self.svc.evaluate_samples(samples)
        self.assertTrue(res.is_valid)
        by_name = {s.stratum: s for s in res.strata}
        self.assertEqual(by_name["orphan_slot"].status, "SKIPPED_MISSING_ARM")
        self.assertEqual(by_name["orphan_slot"].weight, 0.0)
        self.assertAlmostEqual(sum(s.weight for s in res.strata), 1.0, places=4)

    def test_insufficient_arm_samples_returns_degraded_status(self) -> None:
        """Arm sample counts below min_arm_samples return INSUFFICIENT_SAMPLE."""
        tiny = [
            StratifiedArmSample(stratum="feed", arm="control", value=100.0),
            StratifiedArmSample(stratum="feed", arm="control", value=102.0),
            StratifiedArmSample(stratum="feed", arm="treatment", value=105.0),
            StratifiedArmSample(stratum="feed", arm="treatment", value=107.0),
        ]
        res = self.svc.evaluate_samples(tiny)
        self.assertFalse(res.is_valid)
        self.assertEqual(res.status, "INSUFFICIENT_SAMPLE")
        self.assertIsNone(res.ci_upper_relative)


if __name__ == "__main__":
    unittest.main()
