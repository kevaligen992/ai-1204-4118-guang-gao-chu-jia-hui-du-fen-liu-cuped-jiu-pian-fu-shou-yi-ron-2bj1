"""Service facade for calibrated negative-lift circuit breaking with OOD outlier filtering."""

from __future__ import annotations

from cuped_gatekeeper.bootstrap_ci_engine.contracts import BootstrapCIResult, BootstrapConfig
from cuped_gatekeeper.bootstrap_ci_engine.service import BootstrapCIEngineService
from cuped_gatekeeper.cuped_variance_reducer.contracts import CupedAdjustmentResult
from cuped_gatekeeper.negative_lift_breaker.contracts import (
    BreakerDecision,
    BreakerPolicy,
    OutlierAuditReport,
)
from cuped_gatekeeper.negative_lift_breaker.ood_calibrated_breaker import (
    detect_ood_spend_outliers,
    evaluate_breaker_verdict,
)


class NegativeLiftBreakerService:
    """Runs OOD spend quarantine (TRAP-44), recalibrates bootstrap CI, and emits rollback decisions."""

    def __init__(
        self,
        policy: BreakerPolicy | None = None,
        bootstrap_service: BootstrapCIEngineService | None = None,
    ) -> None:
        self.policy = policy or BreakerPolicy()
        self.policy.validate()
        self.bootstrap_service = bootstrap_service or BootstrapCIEngineService()

    def audit_outliers(
        self,
        cuped_result: CupedAdjustmentResult,
        policy: BreakerPolicy | None = None,
    ) -> OutlierAuditReport:
        """Scan CUPED adjusted observations for extreme OOD spend or billing glitches."""
        active_policy = policy or self.policy
        active_policy.validate()
        return detect_ood_spend_outliers(cuped_result.adjusted_observations, active_policy)

    def evaluate(
        self,
        cuped_result: CupedAdjustmentResult,
        *,
        bootstrap_ci: BootstrapCIResult | None = None,
        bootstrap_config: BootstrapConfig | None = None,
        policy: BreakerPolicy | None = None,
    ) -> tuple[BreakerDecision, BootstrapCIResult]:
        """Evaluate OOD outliers, compute cleaned bootstrap CI, and return calibrated breaker verdict.

        If OOD outliers are quarantined, the bootstrap CI is recomputed on the cleaned cohort
        so single extreme billing spikes cannot trigger spurious rollbacks or hide real drops.
        """
        active_policy = policy or self.policy
        active_policy.validate()
        outlier_audit = detect_ood_spend_outliers(cuped_result.adjusted_observations, active_policy)
        quarantined_ids = frozenset(outlier_audit.quarantined_entity_ids)

        if bootstrap_ci is None or quarantined_ids:
            calibrated_ci = self.bootstrap_service.evaluate_cuped_result(
                cuped_result,
                config=bootstrap_config,
                exclude_entity_ids=quarantined_ids,
            )
        else:
            calibrated_ci = bootstrap_ci

        decision = evaluate_breaker_verdict(
            cuped_result=cuped_result,
            bootstrap_ci=calibrated_ci,
            outlier_audit=outlier_audit,
            policy=active_policy,
        )
        return decision, calibrated_ci
