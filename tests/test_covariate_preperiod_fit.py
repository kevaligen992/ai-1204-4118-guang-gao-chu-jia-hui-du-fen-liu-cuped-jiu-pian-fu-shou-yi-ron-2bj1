"""Unit tests for M2 covariate_preperiod_fit (includes TRAP-32 and TRAP-42)."""

from __future__ import annotations

import math
import unittest

from cuped_gatekeeper.core.ramp_wal_db import PreperiodLeakageError
from cuped_gatekeeper.covariate_preperiod_fit.contracts import (
    AuctionObservation,
    PreperiodCovariateSpec,
)
from cuped_gatekeeper.covariate_preperiod_fit.service import CovariatePreperiodFitService


class TestCovariatePreperiodFit(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = CovariatePreperiodFitService()
        self.start_ts = 1764800000
        self.spec = PreperiodCovariateSpec(
            covariate_name="pre_7d_rpm",
            covariate_version="v2.1",
            experiment_start_ts=self.start_ts,
            transform_mode="raw",
            min_preperiod_samples=10,
        )

    def _make_linear_preperiod(self, offset: float = 0.0, slope: float = 0.8) -> list[AuctionObservation]:
        rows: list[AuctionObservation] = []
        for idx in range(20):
            delta = (idx - 9.5) * 3.0
            x_val = offset + delta
            y_val = 40.0 + slope * delta
            rows.append(
                AuctionObservation(
                    entity_id=f"u_{idx:02d}",
                    stratum="feed",
                    arm="baseline",
                    window_phase="preperiod",
                    obs_ts=self.start_ts - 5000 + idx * 100,
                    covariate_x=x_val,
                    outcome_y=y_val,
                    spend=max(1.0, y_val),
                    ecpm=15.0,
                )
            )
        return rows

    def test_exact_linear_slope_recovery(self) -> None:
        """Exact linear Y = a + 0.8*X recovers theta=0.8 and expected variance reduction ~100%."""
        obs = self._make_linear_preperiod(offset=100.0, slope=0.8)
        est = self.svc.fit_theta(obs, self.spec)
        self.assertAlmostEqual(est.theta, 0.8, places=6)
        self.assertAlmostEqual(est.correlation_r, 1.0, places=6)
        self.assertGreater(est.expected_variance_reduction_pct, 99.9)
        self.assertEqual(est.degenerate_reason, "")

    def test_welford_large_offset_numerical_stability_trap_32(self) -> None:
        """TRAP-32: Welford estimator avoids catastrophic cancellation at X ~ 1e9 + delta."""
        obs = self._make_linear_preperiod(offset=1_000_000_000.0, slope=0.75)
        est = self.svc.fit_theta(obs, self.spec)
        self.assertTrue(math.isfinite(est.theta))
        self.assertAlmostEqual(est.theta, 0.75, places=5)
        self.assertGreater(est.preperiod_var_x, 0.0)
        self.assertEqual(est.degenerate_reason, "")

    def test_constant_covariate_returns_safe_zero_theta_trap_32(self) -> None:
        """TRAP-32: Zero-variance constant covariate degrades gracefully to theta=0.0 without NaN."""
        obs = [
            AuctionObservation(
                entity_id=f"c_{i}",
                stratum="search",
                arm="baseline",
                window_phase="preperiod",
                obs_ts=self.start_ts - 2000 + i * 50,
                covariate_x=99.5,
                outcome_y=50.0 + i * 2.0,
            )
            for i in range(14)
        ]
        est = self.svc.fit_theta(obs, self.spec)
        self.assertEqual(est.theta, 0.0)
        self.assertEqual(est.degenerate_reason, "constant_or_zero_variance_covariate")

    def test_reject_treatment_period_leakage_trap_42(self) -> None:
        """TRAP-42: Strict pre-period isolation rejects treatment-arm or post-start records."""
        pre_obs = self._make_linear_preperiod(offset=100.0, slope=0.8)
        leaked_treatment = AuctionObservation(
            entity_id="leaked_trt",
            stratum="feed",
            arm="treatment",
            window_phase="experiment",
            obs_ts=self.start_ts + 120,
            covariate_x=110.0,
            outcome_y=999.0,
        )
        with self.assertRaises(PreperiodLeakageError) as ctx:
            self.svc.fit_theta([*pre_obs, leaked_treatment], self.spec, strict_isolation=True)
        self.assertEqual(ctx.exception.details["leaked_count"], 1)

        post_start_baseline = AuctionObservation(
            entity_id="leaked_ts",
            stratum="feed",
            arm="baseline",
            window_phase="preperiod",
            obs_ts=self.start_ts,
            covariate_x=110.0,
            outcome_y=80.0,
        )
        with self.assertRaises(PreperiodLeakageError):
            self.svc.fit_theta([*pre_obs, post_start_baseline], self.spec, strict_isolation=True)

    def test_mixed_stream_drops_treatment_outcomes_without_bias_trap_42(self) -> None:
        """TRAP-42: Mixed-stream helper filters out post-start/treatment rows leaving theta invariant."""
        pre_obs = self._make_linear_preperiod(offset=100.0, slope=0.65)
        leaked = [
            AuctionObservation(
                entity_id=f"trt_{i}",
                stratum="feed",
                arm="treatment",
                window_phase="experiment",
                obs_ts=self.start_ts + 60 + i * 30,
                covariate_x=100.0 + i,
                outcome_y=-500.0 * (i + 1),
            )
            for i in range(5)
        ]
        est_clean = self.svc.fit_theta(pre_obs, self.spec)
        est_mixed, dropped = self.svc.estimate_from_mixed_stream([*pre_obs, *leaked], self.spec)
        self.assertEqual(dropped, 5)
        self.assertAlmostEqual(est_mixed.theta, est_clean.theta, places=9)

    def test_transform_modes_and_insufficient_sample_fallback(self) -> None:
        """Log1p/winsorized transforms alter spec fingerprint; too few samples return theta=0.0."""
        obs = self._make_linear_preperiod(offset=200.0, slope=0.5)
        log_spec = PreperiodCovariateSpec(
            covariate_name="pre_7d_rpm",
            covariate_version="v2.1",
            experiment_start_ts=self.start_ts,
            transform_mode="log1p",
            min_preperiod_samples=10,
        )
        self.assertNotEqual(self.svc.spec_fingerprint(self.spec), self.svc.spec_fingerprint(log_spec))
        est_log = self.svc.fit_theta(obs, log_spec)
        self.assertGreater(est_log.theta, 0.0)

        short_est = self.svc.fit_theta(obs[:4], self.spec)
        self.assertEqual(short_est.theta, 0.0)
        self.assertIn("insufficient_preperiod_samples", short_est.degenerate_reason)


if __name__ == "__main__":
    unittest.main()
