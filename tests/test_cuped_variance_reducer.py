"""Unit tests for M3 cuped_variance_reducer (includes TRAP-54 config-hash cache invalidation)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from cuped_gatekeeper.core.ramp_wal_db import RampWalDatabase
from cuped_gatekeeper.covariate_preperiod_fit.contracts import (
    AuctionObservation,
    PreperiodCovariateSpec,
)
from cuped_gatekeeper.cuped_variance_reducer.contracts import CupedEvalRequest
from cuped_gatekeeper.cuped_variance_reducer.service import CupedVarianceReducerService


class TestCupedVarianceReducer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = RampWalDatabase(Path(self._tmp.name) / "cuped.sqlite3")
        self.svc = CupedVarianceReducerService(self.db)
        fixture_path = Path(__file__).resolve().parents[1] / "sample_data" / "normal_bidding_cuped.json"
        self.fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        self.pre_obs = tuple(AuctionObservation(**r) for r in self.fixture["preperiod_observations"])
        self.exp_obs = tuple(AuctionObservation(**r) for r in self.fixture["experiment_observations"])
        self.spec_v1 = PreperiodCovariateSpec(**self.fixture["covariate_spec"])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cuped_reduces_variance_substantially_on_correlated_bidding_data(self) -> None:
        """Correlated pre-period covariate achieves substantial (>50%) variance reduction."""
        req = CupedEvalRequest(
            experiment_id=self.fixture["experiment_id"],
            covariate_spec=self.spec_v1,
            preperiod_observations=self.pre_obs,
            experiment_observations=self.exp_obs,
        )
        res = self.svc.evaluate(req)
        self.assertFalse(res.cache_hit)
        self.assertGreater(res.overall_variance_reduction_pct, 50.0)
        self.assertGreater(res.adjusted_relative_lift, 0.03)
        self.assertGreater(res.z_score, 2.0)

    def test_repeated_identical_request_hits_cache(self) -> None:
        """Identical experiment + covariate spec + sample fingerprint returns a cache hit."""
        req = CupedEvalRequest(
            experiment_id=self.fixture["experiment_id"],
            covariate_spec=self.spec_v1,
            preperiod_observations=self.pre_obs,
            experiment_observations=self.exp_obs,
        )
        first = self.svc.evaluate(req)
        second = self.svc.evaluate(req)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(first.cache_key, second.cache_key)
        self.assertAlmostEqual(first.adjusted_relative_lift, second.adjusted_relative_lift, places=9)

    def test_covariate_spec_change_invalidates_cache_trap_54(self) -> None:
        """TRAP-54: Changing covariate_version or transform_mode invalidates stale cache entries."""
        req_v1 = CupedEvalRequest(
            experiment_id=self.fixture["experiment_id"],
            covariate_spec=self.spec_v1,
            preperiod_observations=self.pre_obs,
            experiment_observations=self.exp_obs,
        )
        res_v1 = self.svc.evaluate(req_v1)

        spec_v2 = PreperiodCovariateSpec(
            covariate_name=self.spec_v1.covariate_name,
            covariate_version="v2.2_log1p",
            experiment_start_ts=self.spec_v1.experiment_start_ts,
            transform_mode="log1p",
            min_preperiod_samples=self.spec_v1.min_preperiod_samples,
        )
        req_v2 = CupedEvalRequest(
            experiment_id=self.fixture["experiment_id"],
            covariate_spec=spec_v2,
            preperiod_observations=self.pre_obs,
            experiment_observations=self.exp_obs,
        )
        res_v2 = self.svc.evaluate(req_v2)

        self.assertFalse(res_v2.cache_hit)
        self.assertNotEqual(res_v1.cache_key, res_v2.cache_key)
        self.assertNotEqual(res_v1.covariate_spec_hash, res_v2.covariate_spec_hash)
        self.assertIn(res_v1.cache_key, res_v2.invalidated_previous_keys)

        meta_rows = self.svc.list_cache_metadata(self.fixture["experiment_id"])
        self.assertEqual(len(meta_rows), 1)
        self.assertEqual(meta_rows[0]["cache_key"], res_v2.cache_key)

    def test_sample_mutation_changes_cache_key_without_stale_reuse(self) -> None:
        """Altering experiment sample values yields a new cache key and recomputes lift."""
        req_a = CupedEvalRequest(
            experiment_id=self.fixture["experiment_id"],
            covariate_spec=self.spec_v1,
            preperiod_observations=self.pre_obs,
            experiment_observations=self.exp_obs,
        )
        res_a = self.svc.evaluate(req_a)

        mutated = list(self.exp_obs)
        first_obs = mutated[0]
        mutated[0] = AuctionObservation(
            entity_id=first_obs.entity_id,
            stratum=first_obs.stratum,
            arm=first_obs.arm,
            window_phase=first_obs.window_phase,
            obs_ts=first_obs.obs_ts,
            covariate_x=first_obs.covariate_x,
            outcome_y=first_obs.outcome_y + 25.0,
            spend=first_obs.spend,
            ecpm=first_obs.ecpm,
        )
        req_b = CupedEvalRequest(
            experiment_id=self.fixture["experiment_id"],
            covariate_spec=self.spec_v1,
            preperiod_observations=self.pre_obs,
            experiment_observations=tuple(mutated),
        )
        res_b = self.svc.evaluate(req_b)
        self.assertFalse(res_b.cache_hit)
        self.assertNotEqual(res_a.cache_key, res_b.cache_key)

    def test_pooled_mean_preserves_unbiased_lift_when_theta_zero(self) -> None:
        """When covariate is constant (theta=0), CUPED adjusted lift equals raw lift exactly."""
        const_pre = tuple(
            AuctionObservation(
                entity_id=obs.entity_id,
                stratum=obs.stratum,
                arm=obs.arm,
                window_phase=obs.window_phase,
                obs_ts=obs.obs_ts,
                covariate_x=10.0,
                outcome_y=obs.outcome_y,
                spend=obs.spend,
                ecpm=obs.ecpm,
            )
            for obs in self.pre_obs
        )
        req = CupedEvalRequest(
            experiment_id="exp_const_x",
            covariate_spec=self.spec_v1,
            preperiod_observations=const_pre,
            experiment_observations=self.exp_obs,
        )
        res = self.svc.evaluate(req)
        self.assertEqual(res.theta_estimate.theta, 0.0)
        self.assertAlmostEqual(res.adjusted_absolute_lift, res.raw_absolute_lift, places=9)


if __name__ == "__main__":
    unittest.main()
