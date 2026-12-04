"""Calibrated negative-lift circuit breaker with robust MAD/IQR OOD outlier rejection (TRAP-44)."""

from __future__ import annotations

import math
from typing import Sequence

from cuped_gatekeeper.bootstrap_ci_engine.contracts import BootstrapCIResult
from cuped_gatekeeper.cuped_variance_reducer.contracts import (
    AdjustedObservation,
    CupedAdjustmentResult,
)
from cuped_gatekeeper.negative_lift_breaker.contracts import (
    BreakerDecision,
    BreakerPolicy,
    GuardrailCheckItem,
    OutlierAuditReport,
)


def _median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


def _mean_and_var(values: Sequence[float]) -> tuple[float, float]:
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    mean = sum(values) / n
    if n == 1:
        return mean, 0.0
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    return mean, max(0.0, var)


def detect_ood_spend_outliers(
    observations: Sequence[AdjustedObservation],
    policy: BreakerPolicy,
) -> OutlierAuditReport:
    """Identify OOD extreme-spend or billing-glitch auction observations via robust MAD + hard cap (TRAP-44).

    Robust median + scaled MAD (1.4826 * MAD) is immune to masking by extreme spikes such as
    a 1e8 spend telemetry glitch. Observations exceeding either the MAD upper fence or
    policy.ood_max_abs_spend (or negative spend) are quarantined before breaker calibration.
    """
    total = len(observations)
    if total == 0:
        return OutlierAuditReport(
            total_observations=0,
            quarantined_count=0,
            quarantined_ratio=0.0,
            quarantined_entity_ids=(),
            spend_median=0.0,
            spend_mad=0.0,
            spend_upper_fence=policy.ood_max_abs_spend,
            excessive_corruption=False,
        )

    spends = [abs(obs.spend) for obs in observations]
    spend_med = _median(spends)
    abs_devs = [abs(s - spend_med) for s in spends]
    raw_mad = _median(abs_devs)
    scaled_mad = 1.4826 * raw_mad
    # When spends are tightly clustered, keep a minimum floor relative to median to avoid false flags.
    effective_scale = max(scaled_mad, max(1.0, spend_med * 0.25))
    mad_fence = spend_med + policy.ood_mad_multiplier * effective_scale
    upper_fence = min(policy.ood_max_abs_spend, max(mad_fence, spend_med * 4.0 + 100.0))

    adj_vals = [obs.adjusted_y for obs in observations]
    y_med = _median(adj_vals)
    y_mad = 1.4826 * _median([abs(v - y_med) for v in adj_vals])
    y_scale = max(y_mad, max(1.0, abs(y_med) * 0.35))
    y_fence = policy.ood_mad_multiplier * 2.0 * y_scale

    quarantined: list[str] = []
    for obs in observations:
        is_bad_spend = obs.spend < 0.0 or obs.spend > upper_fence or obs.spend > policy.ood_max_abs_spend
        is_extreme_y = abs(obs.adjusted_y - y_med) > y_fence and abs(obs.adjusted_y) > 5000.0
        if is_bad_spend or is_extreme_y:
            quarantined.append(obs.entity_id)

    ratio = len(quarantined) / float(total)
    return OutlierAuditReport(
        total_observations=total,
        quarantined_count=len(quarantined),
        quarantined_ratio=round(ratio, 6),
        quarantined_entity_ids=tuple(sorted(quarantined)),
        spend_median=round(spend_med, 4),
        spend_mad=round(scaled_mad, 4),
        spend_upper_fence=round(upper_fence, 4),
        excessive_corruption=ratio > policy.max_ood_quarantine_ratio,
    )


def compute_calibrated_lift_and_z(
    observations: Sequence[AdjustedObservation],
    quarantined_ids: frozenset[str],
) -> tuple[float, float, float, float]:
    """Recompute CUPED relative lift, z-score, and eCPM relative delta after excluding OOD entities."""
    ctrl = [obs for obs in observations if obs.arm == "control" and obs.entity_id not in quarantined_ids]
    trt = [obs for obs in observations if obs.arm == "treatment" and obs.entity_id not in quarantined_ids]
    if not ctrl or not trt:
        return 0.0, 0.0, 0.0, 0.0

    ctrl_mean, ctrl_var = _mean_and_var([obs.adjusted_y for obs in ctrl])
    trt_mean, trt_var = _mean_and_var([obs.adjusted_y for obs in trt])
    abs_lift = trt_mean - ctrl_mean
    rel_lift = (abs_lift / abs(ctrl_mean)) if abs(ctrl_mean) > 1e-12 else 0.0

    se_sq = (ctrl_var / len(ctrl)) + (trt_var / len(trt))
    se = math.sqrt(max(0.0, se_sq))
    z_score = (abs_lift / se) if se > 1e-12 else 0.0

    ctrl_ecpm = sum(obs.ecpm for obs in ctrl) / len(ctrl)
    trt_ecpm = sum(obs.ecpm for obs in trt) / len(trt)
    ecpm_rel_delta = ((trt_ecpm - ctrl_ecpm) / abs(ctrl_ecpm)) if abs(ctrl_ecpm) > 1e-12 else 0.0
    return rel_lift, z_score, ecpm_rel_delta, abs_lift


def evaluate_breaker_verdict(
    cuped_result: CupedAdjustmentResult,
    bootstrap_ci: BootstrapCIResult,
    outlier_audit: OutlierAuditReport,
    policy: BreakerPolicy,
) -> BreakerDecision:
    """Combine OOD-cleaned CUPED lift, bootstrap CI bounds, and guardrails into a calibrated verdict."""
    policy.validate()
    quarantined_set = frozenset(outlier_audit.quarantined_entity_ids)
    rel_lift, z_score, ecpm_delta, _ = compute_calibrated_lift_and_z(
        cuped_result.adjusted_observations,
        quarantined_set,
    )

    guardrails: list[GuardrailCheckItem] = [
        GuardrailCheckItem(
            name="ood_quarantine_ratio",
            passed=not outlier_audit.excessive_corruption,
            observed_value=outlier_audit.quarantined_ratio,
            threshold_value=policy.max_ood_quarantine_ratio,
            detail=f"quarantined={outlier_audit.quarantined_count}/{outlier_audit.total_observations}",
        ),
        GuardrailCheckItem(
            name="ecpm_drop_guardrail",
            passed=ecpm_delta >= policy.max_ecpm_drop_ratio,
            observed_value=round(ecpm_delta, 6),
            threshold_value=policy.max_ecpm_drop_ratio,
            detail=f"ecpm_rel_delta={ecpm_delta:.4f}",
        ),
        GuardrailCheckItem(
            name="bootstrap_ci_validity",
            passed=bootstrap_ci.is_valid,
            observed_value=1.0 if bootstrap_ci.is_valid else 0.0,
            threshold_value=1.0,
            detail=bootstrap_ci.status if bootstrap_ci.is_valid else bootstrap_ci.warning_reason,
        ),
    ]

    reasons: list[str] = []
    if outlier_audit.quarantined_count > 0:
        reasons.append(
            f"Quarantined {outlier_audit.quarantined_count} OOD spend/outcome outliers before calibration"
        )

    if outlier_audit.excessive_corruption:
        reasons.append(
            f"OOD corruption ratio {outlier_audit.quarantined_ratio:.2%} exceeds limit {policy.max_ood_quarantine_ratio:.2%}"
        )
        return BreakerDecision(
            experiment_id=cuped_result.experiment_id,
            action="QUARANTINE_OOD",
            severity="CRITICAL",
            calibrated_relative_lift=rel_lift,
            calibrated_z_score=z_score,
            ci_lower_relative=bootstrap_ci.ci_lower_relative,
            ci_upper_relative=bootstrap_ci.ci_upper_relative,
            should_rollback=False,
            should_freeze_ramps=True,
            outlier_audit=outlier_audit,
            guardrails=tuple(guardrails),
            reasons=tuple(reasons),
        )

    if not bootstrap_ci.is_valid:
        reasons.append(f"Bootstrap CI degraded ({bootstrap_ci.status}: {bootstrap_ci.warning_reason}); holding rollout")
        return BreakerDecision(
            experiment_id=cuped_result.experiment_id,
            action="HOLD",
            severity="WARNING",
            calibrated_relative_lift=rel_lift,
            calibrated_z_score=z_score,
            ci_lower_relative=None,
            ci_upper_relative=None,
            should_rollback=False,
            should_freeze_ramps=False,
            outlier_audit=outlier_audit,
            guardrails=tuple(guardrails),
            reasons=tuple(reasons),
        )

    ci_lo = bootstrap_ci.ci_lower_relative if bootstrap_ci.ci_lower_relative is not None else 0.0
    ci_hi = bootstrap_ci.ci_upper_relative if bootstrap_ci.ci_upper_relative is not None else 0.0

    severe_drop = rel_lift <= policy.severe_negative_lift_trigger and ci_hi < 0.0
    stat_sig_negative = (
        rel_lift <= policy.min_negative_lift_trigger
        and ci_hi < 0.0
        and z_score <= policy.max_z_score_for_rollback
    )
    ecpm_breach = ecpm_delta < policy.max_ecpm_drop_ratio and ci_hi < 0.0

    if severe_drop or stat_sig_negative or ecpm_breach:
        if severe_drop:
            reasons.append(f"Severe negative CUPED lift {rel_lift:.4f} <= {policy.severe_negative_lift_trigger:.4f}")
        if stat_sig_negative:
            reasons.append(
                f"Statistically significant negative lift {rel_lift:.4f} (z={z_score:.2f}, CI_upper={ci_hi:.4f})"
            )
        if ecpm_breach:
            reasons.append(f"eCPM guardrail breached ({ecpm_delta:.4f} < {policy.max_ecpm_drop_ratio:.4f})")
        return BreakerDecision(
            experiment_id=cuped_result.experiment_id,
            action="ROLLBACK",
            severity="CRITICAL" if severe_drop else "HIGH",
            calibrated_relative_lift=rel_lift,
            calibrated_z_score=z_score,
            ci_lower_relative=ci_lo,
            ci_upper_relative=ci_hi,
            should_rollback=True,
            should_freeze_ramps=True,
            outlier_audit=outlier_audit,
            guardrails=tuple(guardrails),
            reasons=tuple(reasons),
        )

    if rel_lift >= policy.min_promote_lift and ci_lo > 0.0:
        reasons.append(
            f"Positive CUPED lift {rel_lift:.4f} with strictly positive 95% CI [{ci_lo:.4f}, {ci_hi:.4f}]"
        )
        return BreakerDecision(
            experiment_id=cuped_result.experiment_id,
            action="PROMOTE",
            severity="INFO",
            calibrated_relative_lift=rel_lift,
            calibrated_z_score=z_score,
            ci_lower_relative=ci_lo,
            ci_upper_relative=ci_hi,
            should_rollback=False,
            should_freeze_ramps=False,
            outlier_audit=outlier_audit,
            guardrails=tuple(guardrails),
            reasons=tuple(reasons),
        )

    reasons.append(f"Lift {rel_lift:.4f} with CI [{ci_lo:.4f}, {ci_hi:.4f}] is inconclusive; holding current stage")
    return BreakerDecision(
        experiment_id=cuped_result.experiment_id,
        action="HOLD",
        severity="INFO",
        calibrated_relative_lift=rel_lift,
        calibrated_z_score=z_score,
        ci_lower_relative=ci_lo,
        ci_upper_relative=ci_hi,
        should_rollback=False,
        should_freeze_ramps=False,
        outlier_audit=outlier_audit,
        guardrails=tuple(guardrails),
        reasons=tuple(reasons),
    )
