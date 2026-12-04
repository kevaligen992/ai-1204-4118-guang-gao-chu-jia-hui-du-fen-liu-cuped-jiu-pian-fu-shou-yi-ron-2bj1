"""Data contracts for pre-period covariate observations and fitted CUPED theta estimates."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any


VALID_PHASES: frozenset[str] = frozenset({"preperiod", "experiment"})
VALID_ARMS: frozenset[str] = frozenset({"control", "treatment", "baseline"})
VALID_TRANSFORMS: frozenset[str] = frozenset({"raw", "log1p", "winsorized"})


@dataclass(frozen=True)
class AuctionObservation:
    """Single user/slot ad-bidding observation carrying covariate X and target revenue/RPM Y."""

    entity_id: str
    stratum: str
    arm: str
    window_phase: str
    obs_ts: int
    covariate_x: float
    outcome_y: float
    spend: float = 0.0
    ecpm: float = 0.0

    def validate(self) -> None:
        if not self.entity_id.strip():
            raise ValueError("entity_id must be non-empty")
        if self.arm not in VALID_ARMS:
            raise ValueError(f"Unsupported arm: {self.arm}")
        if self.window_phase not in VALID_PHASES:
            raise ValueError(f"Unsupported window_phase: {self.window_phase}")
        for field_name, val in (
            ("covariate_x", self.covariate_x),
            ("outcome_y", self.outcome_y),
            ("spend", self.spend),
            ("ecpm", self.ecpm),
        ):
            if not math.isfinite(val):
                raise ValueError(f"{field_name} must be finite, got {val}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PreperiodCovariateSpec:
    """Canonical specification describing which pre-period covariate and transform govern theta fitting."""

    covariate_name: str
    covariate_version: str
    experiment_start_ts: int
    transform_mode: str = "raw"
    winsor_cap: float | None = None
    min_preperiod_samples: int = 10
    min_covariate_variance: float = 1e-12

    def validate(self) -> None:
        if not self.covariate_name.strip() or not self.covariate_version.strip():
            raise ValueError("covariate_name and covariate_version must be non-empty")
        if self.transform_mode not in VALID_TRANSFORMS:
            raise ValueError(f"Unsupported transform_mode: {self.transform_mode}")
        if self.min_preperiod_samples < 2:
            raise ValueError("min_preperiod_samples must be >= 2")
        if self.min_covariate_variance <= 0.0:
            raise ValueError("min_covariate_variance must be positive")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WelfordMomentStats:
    """Numerically stabilized one-pass sample moments computed via Welford's online algorithm."""

    count: int
    mean_x: float
    mean_y: float
    var_x: float
    var_y: float
    cov_xy: float
    correlation_r: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ThetaEstimate:
    """Immutable pre-period fitted theta and diagnostic metadata for CUPED adjustment."""

    theta: float
    preperiod_mean_x: float
    preperiod_var_x: float
    preperiod_cov_xy: float
    correlation_r: float
    expected_variance_reduction_pct: float
    sample_count: int
    degenerate_reason: str
    spec_hash: str
    strict_preperiod_isolated: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
