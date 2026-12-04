"""Data contracts for negative-lift circuit breaking, OOD spend quarantine, and guardrails."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from cuped_gatekeeper.core.ramp_wal_db import BreakerThresholdError


@dataclass(frozen=True)
class BreakerPolicy:
    """Calibrated thresholds governing rollback, hold, promote, and OOD spend quarantine."""

    min_negative_lift_trigger: float = -0.025
    severe_negative_lift_trigger: float = -0.06
    max_z_score_for_rollback: float = -1.96
    min_promote_lift: float = 0.01
    ood_mad_multiplier: float = 6.5
    ood_max_abs_spend: float = 50000.0
    max_ood_quarantine_ratio: float = 0.15
    max_ecpm_drop_ratio: float = -0.05

    def validate(self) -> None:
        if self.min_negative_lift_trigger >= 0.0:
            raise BreakerThresholdError("min_negative_lift_trigger must be negative")
        if self.severe_negative_lift_trigger > self.min_negative_lift_trigger:
            raise BreakerThresholdError(
                "severe_negative_lift_trigger must be <= min_negative_lift_trigger"
            )
        if self.max_z_score_for_rollback >= 0.0:
            raise BreakerThresholdError("max_z_score_for_rollback must be negative")
        if self.ood_mad_multiplier <= 1.0 or self.ood_max_abs_spend <= 0.0:
            raise BreakerThresholdError("OOD MAD multiplier and max_abs_spend must be positive")
        if not (0.0 < self.max_ood_quarantine_ratio <= 0.5):
            raise BreakerThresholdError("max_ood_quarantine_ratio must lie in (0, 0.5]")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class OutlierAuditReport:
    """Summary of OOD extreme-spend / extreme-outcome auction observations quarantined (TRAP-44)."""

    total_observations: int
    quarantined_count: int
    quarantined_ratio: float
    quarantined_entity_ids: tuple[str, ...]
    spend_median: float
    spend_mad: float
    spend_upper_fence: float
    excessive_corruption: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class GuardrailCheckItem:
    """Single business guardrail check contributing to the final circuit-breaker verdict."""

    name: str
    passed: bool
    observed_value: float
    threshold_value: float
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BreakerDecision:
    """Final gatekeeper verdict (PROMOTE / HOLD / ROLLBACK / QUARANTINE_OOD) with calibration details."""

    experiment_id: str
    action: str
    severity: str
    calibrated_relative_lift: float
    calibrated_z_score: float
    ci_lower_relative: float | None
    ci_upper_relative: float | None
    should_rollback: bool
    should_freeze_ramps: bool
    outlier_audit: OutlierAuditReport
    guardrails: tuple[GuardrailCheckItem, ...]
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "action": self.action,
            "severity": self.severity,
            "calibrated_relative_lift": round(self.calibrated_relative_lift, 6),
            "calibrated_z_score": round(self.calibrated_z_score, 6),
            "ci_lower_relative": None if self.ci_lower_relative is None else round(self.ci_lower_relative, 6),
            "ci_upper_relative": None if self.ci_upper_relative is None else round(self.ci_upper_relative, 6),
            "should_rollback": self.should_rollback,
            "should_freeze_ramps": self.should_freeze_ramps,
            "outlier_audit": self.outlier_audit.to_dict(),
            "guardrails": [g.to_dict() for g in self.guardrails],
            "reasons": list(self.reasons),
        }
