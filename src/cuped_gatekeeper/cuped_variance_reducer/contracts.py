"""Data contracts for CUPED variance reduction requests, adjusted arms, and cache metadata."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from cuped_gatekeeper.covariate_preperiod_fit.contracts import (
    AuctionObservation,
    PreperiodCovariateSpec,
    ThetaEstimate,
)


@dataclass(frozen=True)
class CupedEvalRequest:
    """Input bundle for CUPED variance-reduced lift estimation on a bidding experiment."""

    experiment_id: str
    covariate_spec: PreperiodCovariateSpec
    preperiod_observations: tuple[AuctionObservation, ...]
    experiment_observations: tuple[AuctionObservation, ...]
    strict_preperiod_isolation: bool = True

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "covariate_spec": self.covariate_spec.to_dict(),
            "preperiod_count": len(self.preperiod_observations),
            "experiment_count": len(self.experiment_observations),
        }


@dataclass(frozen=True)
class AdjustedObservation:
    """Single experiment-period observation after applying CUPED adjustment Y - theta*(X - mu_X)."""

    entity_id: str
    stratum: str
    arm: str
    raw_y: float
    transformed_x: float
    adjusted_y: float
    spend: float
    ecpm: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AdjustedArmMetrics:
    """Raw and CUPED-adjusted summary statistics for a single experiment arm."""

    arm: str
    sample_count: int
    raw_mean: float
    raw_variance: float
    adjusted_mean: float
    adjusted_variance: float
    mean_spend: float
    mean_ecpm: float
    variance_reduction_pct: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CupedAdjustmentResult:
    """Complete CUPED evaluation output including variance reduction, z-score, and cache lineage."""

    experiment_id: str
    cache_key: str
    covariate_spec_hash: str
    cache_hit: bool
    invalidated_previous_keys: tuple[str, ...]
    theta_estimate: ThetaEstimate
    control_metrics: AdjustedArmMetrics
    treatment_metrics: AdjustedArmMetrics
    raw_absolute_lift: float
    raw_relative_lift: float
    adjusted_absolute_lift: float
    adjusted_relative_lift: float
    adjusted_std_error: float
    z_score: float
    overall_variance_reduction_pct: float
    adjusted_observations: tuple[AdjustedObservation, ...]

    def to_dict(self, include_observations: bool = False) -> dict[str, Any]:
        data = {
            "experiment_id": self.experiment_id,
            "cache_key": self.cache_key,
            "covariate_spec_hash": self.covariate_spec_hash,
            "cache_hit": self.cache_hit,
            "invalidated_previous_keys": list(self.invalidated_previous_keys),
            "theta_estimate": self.theta_estimate.to_dict(),
            "control_metrics": self.control_metrics.to_dict(),
            "treatment_metrics": self.treatment_metrics.to_dict(),
            "raw_absolute_lift": round(self.raw_absolute_lift, 6),
            "raw_relative_lift": round(self.raw_relative_lift, 6),
            "adjusted_absolute_lift": round(self.adjusted_absolute_lift, 6),
            "adjusted_relative_lift": round(self.adjusted_relative_lift, 6),
            "adjusted_std_error": round(self.adjusted_std_error, 6),
            "z_score": round(self.z_score, 6),
            "overall_variance_reduction_pct": round(self.overall_variance_reduction_pct, 4),
            "adjusted_observation_count": len(self.adjusted_observations),
        }
        if include_observations:
            data["adjusted_observations"] = [obs.to_dict() for obs in self.adjusted_observations]
        return data
