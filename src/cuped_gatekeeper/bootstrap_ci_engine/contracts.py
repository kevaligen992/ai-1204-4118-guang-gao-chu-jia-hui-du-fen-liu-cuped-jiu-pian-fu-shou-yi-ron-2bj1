"""Data contracts for stratified bootstrap resampling and confidence interval diagnostics."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class BootstrapConfig:
    """Deterministic configuration controlling stratified bootstrap iterations and quantiles."""

    iterations: int = 400
    confidence_level: float = 0.95
    seed: int = 20261204
    min_arm_samples: int = 6

    def validate(self) -> None:
        if self.iterations < 20:
            raise ValueError("iterations must be >= 20")
        if not (0.5 <= self.confidence_level < 1.0):
            raise ValueError("confidence_level must lie in [0.5, 1.0)")
        if self.min_arm_samples < 1:
            raise ValueError("min_arm_samples must be >= 1")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class StratifiedArmSample:
    """Single CUPED-adjusted observation tagged with arm and traffic stratum."""

    stratum: str
    arm: str
    value: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class StratumCoverage:
    """Per-stratum sample coverage and weight summary used during stratified resampling."""

    stratum: str
    control_count: int
    treatment_count: int
    weight: float
    status: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BootstrapCIResult:
    """Stratified bootstrap confidence interval output with empty-arm safe diagnostics."""

    status: str
    is_valid: bool
    seed: int
    iterations: int
    confidence_level: float
    control_count: int
    treatment_count: int
    point_absolute_lift: float | None
    point_relative_lift: float | None
    ci_lower_relative: float | None
    ci_upper_relative: float | None
    ci_lower_absolute: float | None
    ci_upper_absolute: float | None
    bootstrap_std_error: float | None
    two_sided_p_value: float | None
    strata: tuple[StratumCoverage, ...]
    warning_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "is_valid": self.is_valid,
            "seed": self.seed,
            "iterations": self.iterations,
            "confidence_level": self.confidence_level,
            "control_count": self.control_count,
            "treatment_count": self.treatment_count,
            "point_absolute_lift": None if self.point_absolute_lift is None else round(self.point_absolute_lift, 6),
            "point_relative_lift": None if self.point_relative_lift is None else round(self.point_relative_lift, 6),
            "ci_lower_relative": None if self.ci_lower_relative is None else round(self.ci_lower_relative, 6),
            "ci_upper_relative": None if self.ci_upper_relative is None else round(self.ci_upper_relative, 6),
            "ci_lower_absolute": None if self.ci_lower_absolute is None else round(self.ci_lower_absolute, 6),
            "ci_upper_absolute": None if self.ci_upper_absolute is None else round(self.ci_upper_absolute, 6),
            "bootstrap_std_error": None if self.bootstrap_std_error is None else round(self.bootstrap_std_error, 6),
            "two_sided_p_value": None if self.two_sided_p_value is None else round(self.two_sided_p_value, 6),
            "strata": [s.to_dict() for s in self.strata],
            "warning_reason": self.warning_reason,
        }
