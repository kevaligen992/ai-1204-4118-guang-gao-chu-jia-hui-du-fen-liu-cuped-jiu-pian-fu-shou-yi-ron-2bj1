"""Service facade for strict pre-period covariate theta estimation."""

from __future__ import annotations

from typing import Sequence

from cuped_gatekeeper.core.ramp_wal_db import canonical_config_hash
from cuped_gatekeeper.covariate_preperiod_fit.contracts import (
    AuctionObservation,
    PreperiodCovariateSpec,
    ThetaEstimate,
)
from cuped_gatekeeper.covariate_preperiod_fit.welford_theta_estimator import (
    compute_stable_theta,
    compute_welford_moments,
    isolate_preperiod_observations,
    transform_covariate_value,
)


class CovariatePreperiodFitService:
    """Fits CUPED covariate slope theta strictly from pre-period bidding observations."""

    def spec_fingerprint(self, spec: PreperiodCovariateSpec) -> str:
        """Compute canonical SHA-256 fingerprint of a covariate specification."""
        spec.validate()
        return canonical_config_hash(spec.to_dict())

    def transform_value(self, raw_covariate: float, spec: PreperiodCovariateSpec) -> float:
        """Expose configured covariate transform via public service boundary."""
        spec.validate()
        return transform_covariate_value(raw_covariate, spec)

    def fit_theta(
        self,
        preperiod_observations: Sequence[AuctionObservation],
        spec: PreperiodCovariateSpec,
        *,
        strict_isolation: bool = True,
    ) -> ThetaEstimate:
        """Fit theta strictly on pre-period observations using Welford stabilized moments.

        When strict_isolation=True (default), any treatment-arm or post-start observation
        triggers PreperiodLeakageError (TRAP-42). When strict_isolation=False (e.g. degraded
        audit mode), leaked rows are filtered out before fitting while preserving isolation.
        """
        spec.validate()
        clean_preperiod = isolate_preperiod_observations(
            preperiod_observations,
            spec.experiment_start_ts,
            strict=strict_isolation,
        )
        moments = compute_welford_moments(clean_preperiod, spec)
        theta, degenerate_reason = compute_stable_theta(
            moments,
            min_covariate_variance=spec.min_covariate_variance,
            min_preperiod_samples=spec.min_preperiod_samples,
        )
        expected_vr_pct = 0.0 if degenerate_reason else round((moments.correlation_r ** 2) * 100.0, 4)
        return ThetaEstimate(
            theta=theta,
            preperiod_mean_x=moments.mean_x,
            preperiod_var_x=moments.var_x,
            preperiod_cov_xy=moments.cov_xy,
            correlation_r=moments.correlation_r,
            expected_variance_reduction_pct=expected_vr_pct,
            sample_count=moments.count,
            degenerate_reason=degenerate_reason,
            spec_hash=self.spec_fingerprint(spec),
            strict_preperiod_isolated=True,
        )

    def estimate_from_mixed_stream(
        self,
        all_observations: Sequence[AuctionObservation],
        spec: PreperiodCovariateSpec,
    ) -> tuple[ThetaEstimate, int]:
        """Partition a mixed observation stream and fit theta exclusively on pre-period rows.

        Returns (ThetaEstimate, dropped_leakage_count) without ever letting treatment-period
        outcomes influence theta.
        """
        spec.validate()
        clean_preperiod = isolate_preperiod_observations(
            all_observations,
            spec.experiment_start_ts,
            strict=False,
        )
        dropped = len(all_observations) - len(clean_preperiod)
        estimate = self.fit_theta(clean_preperiod, spec, strict_isolation=True)
        return estimate, dropped
