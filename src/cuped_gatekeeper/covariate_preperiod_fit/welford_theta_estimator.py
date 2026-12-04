"""Welford online covariance/variance estimator (TRAP-32) and strict pre-period isolation (TRAP-42)."""

from __future__ import annotations

import math
from typing import Sequence

from cuped_gatekeeper.core.ramp_wal_db import InvalidSampleError, PreperiodLeakageError
from cuped_gatekeeper.covariate_preperiod_fit.contracts import (
    AuctionObservation,
    PreperiodCovariateSpec,
    WelfordMomentStats,
)


def transform_covariate_value(value: float, spec: PreperiodCovariateSpec) -> float:
    """Apply configured deterministic covariate transformation prior to moment accumulation."""
    if spec.transform_mode == "raw":
        return float(value)
    if spec.transform_mode == "log1p":
        if value <= -1.0:
            return math.log1p(max(0.0, value + 1.0))
        return math.log1p(value)
    if spec.transform_mode == "winsorized":
        cap = spec.winsor_cap if spec.winsor_cap is not None else 10000.0
        return max(-cap, min(cap, float(value)))
    raise InvalidSampleError(f"Unsupported transform mode: {spec.transform_mode}")


class WelfordBivariateAccumulator:
    """Numerically stabilized one-pass Welford accumulator for (X, Y) mean, variance, and covariance (TRAP-32).

    Avoids catastrophic cancellation from naive E[X^2] - E[X]^2 when bidding covariates
    carry large offsets (e.g., cumulative lifetime spend 1e9 + small_delta).
    """

    def __init__(self) -> None:
        self._n: int = 0
        self._mean_x: float = 0.0
        self._mean_y: float = 0.0
        self._m2_x: float = 0.0
        self._m2_y: float = 0.0
        self._c_xy: float = 0.0

    def update(self, x: float, y: float) -> None:
        if not (math.isfinite(x) and math.isfinite(y)):
            raise InvalidSampleError(f"Non-finite observation encountered: x={x}, y={y}")
        self._n += 1
        dx = x - self._mean_x
        self._mean_x += dx / self._n
        dy = y - self._mean_y
        self._mean_y += dy / self._n
        dx2 = x - self._mean_x
        dy2 = y - self._mean_y
        self._m2_x += dx * dx2
        self._m2_y += dy * dy2
        self._c_xy += dx * dy2

    def finalize(self) -> WelfordMomentStats:
        if self._n == 0:
            return WelfordMomentStats(
                count=0,
                mean_x=0.0,
                mean_y=0.0,
                var_x=0.0,
                var_y=0.0,
                cov_xy=0.0,
                correlation_r=0.0,
            )
        if self._n == 1:
            return WelfordMomentStats(
                count=1,
                mean_x=self._mean_x,
                mean_y=self._mean_y,
                var_x=0.0,
                var_y=0.0,
                cov_xy=0.0,
                correlation_r=0.0,
            )
        denom = float(self._n - 1)
        var_x = max(0.0, self._m2_x / denom)
        var_y = max(0.0, self._m2_y / denom)
        cov_xy = self._c_xy / denom
        if var_x <= 0.0 or var_y <= 0.0:
            corr = 0.0
        else:
            corr = max(-1.0, min(1.0, cov_xy / math.sqrt(var_x * var_y)))
        return WelfordMomentStats(
            count=self._n,
            mean_x=self._mean_x,
            mean_y=self._mean_y,
            var_x=var_x,
            var_y=var_y,
            cov_xy=cov_xy,
            correlation_r=corr,
        )


def isolate_preperiod_observations(
    observations: Sequence[AuctionObservation],
    experiment_start_ts: int,
    *,
    strict: bool = True,
) -> list[AuctionObservation]:
    """Enforce strict pre-period isolation before fitting CUPED theta (TRAP-42).

    Treatment-period outcomes or rows timestamped at/after experiment_start_ts must never
    contaminate theta estimation. When strict=True, any leaked treatment-period record raises
    PreperiodLeakageError; when strict=False, leaked records are deterministically dropped.
    """
    isolated: list[AuctionObservation] = []
    leaked_ids: list[str] = []
    for obs in observations:
        obs.validate()
        is_post_start = obs.obs_ts >= experiment_start_ts
        is_experiment_phase = obs.window_phase != "preperiod"
        is_treatment_arm = obs.arm == "treatment"
        if is_post_start or is_experiment_phase or is_treatment_arm:
            leaked_ids.append(obs.entity_id)
            continue
        isolated.append(obs)

    if strict and leaked_ids:
        raise PreperiodLeakageError(
            f"Detected {len(leaked_ids)} treatment/post-start records leaking into pre-period theta fit",
            details={
                "leaked_count": len(leaked_ids),
                "sample_entity_ids": leaked_ids[:5],
                "experiment_start_ts": experiment_start_ts,
            },
        )
    return isolated


def compute_welford_moments(
    observations: Sequence[AuctionObservation],
    spec: PreperiodCovariateSpec,
) -> WelfordMomentStats:
    """Accumulate Welford bivariate moments on transformed pre-period covariates and outcomes."""
    acc = WelfordBivariateAccumulator()
    for obs in observations:
        tx = transform_covariate_value(obs.covariate_x, spec)
        acc.update(tx, float(obs.outcome_y))
    return acc.finalize()


def compute_stable_theta(
    moments: WelfordMomentStats,
    min_covariate_variance: float,
    min_preperiod_samples: int,
) -> tuple[float, str]:
    """Compute CUPED theta = Cov(Y, X) / Var(X) with safe degenerate-variance fallback."""
    if moments.count < min_preperiod_samples:
        return 0.0, f"insufficient_preperiod_samples:{moments.count}<{min_preperiod_samples}"
    if moments.var_x <= min_covariate_variance:
        return 0.0, "constant_or_zero_variance_covariate"
    theta = moments.cov_xy / moments.var_x
    if not math.isfinite(theta):
        return 0.0, "non_finite_theta_fallback"
    return theta, ""
