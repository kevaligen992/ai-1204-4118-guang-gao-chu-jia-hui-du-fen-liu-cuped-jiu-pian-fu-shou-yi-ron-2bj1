"""Deterministic seeded stratified bootstrap CI sampler with empty-arm safety (TRAP-43)."""

from __future__ import annotations

import math
import random
from typing import Sequence

from cuped_gatekeeper.bootstrap_ci_engine.contracts import (
    BootstrapCIResult,
    BootstrapConfig,
    StratifiedArmSample,
    StratumCoverage,
)


def percentile_from_sorted(sorted_values: Sequence[float], quantile: float) -> float:
    """Linear-interpolated percentile over a non-empty sorted float sequence."""
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_values[0]
    pos = max(0.0, min(1.0, quantile)) * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_values[lo]
    frac = pos - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def _degraded_result(
    config: BootstrapConfig,
    status: str,
    warning_reason: str,
    control_count: int,
    treatment_count: int,
    strata: tuple[StratumCoverage, ...],
) -> BootstrapCIResult:
    """Return a structured non-crashing CI result when arms or strata lack valid samples (TRAP-43)."""
    return BootstrapCIResult(
        status=status,
        is_valid=False,
        seed=config.seed,
        iterations=config.iterations,
        confidence_level=config.confidence_level,
        control_count=control_count,
        treatment_count=treatment_count,
        point_absolute_lift=None,
        point_relative_lift=None,
        ci_lower_relative=None,
        ci_upper_relative=None,
        ci_lower_absolute=None,
        ci_upper_absolute=None,
        bootstrap_std_error=None,
        two_sided_p_value=None,
        strata=strata,
        warning_reason=warning_reason,
    )


def run_stratified_bootstrap(
    samples: Sequence[StratifiedArmSample],
    config: BootstrapConfig,
) -> BootstrapCIResult:
    """Execute deterministic seeded stratified bootstrap CI across ad-slot strata (TRAP-43).

    Explicitly guards against empty treatment arms, empty control arms, zero-sample input,
    or zero paired strata by returning a structured DEGRADED result instead of raising
    ZeroDivisionError or IndexError.
    """
    config.validate()
    if not samples:
        return _degraded_result(
            config=config,
            status="DEGRADED_ZERO_SAMPLES",
            warning_reason="zero_experiment_samples_provided",
            control_count=0,
            treatment_count=0,
            strata=(),
        )

    grouped: dict[str, dict[str, list[float]]] = {}
    total_control = 0
    total_treatment = 0
    for item in samples:
        if not math.isfinite(item.value):
            continue
        if item.arm not in {"control", "treatment"}:
            continue
        bucket = grouped.setdefault(item.stratum, {"control": [], "treatment": []})
        bucket[item.arm].append(float(item.value))
        if item.arm == "control":
            total_control += 1
        else:
            total_treatment += 1

    # Identify strata that have observations in both control and treatment arms.
    paired_strata: list[tuple[str, list[float], list[float], int]] = []
    coverage_rows: list[StratumCoverage] = []
    total_paired_n = 0
    for stratum_name in sorted(grouped):
        ctrl_vals = grouped[stratum_name]["control"]
        trt_vals = grouped[stratum_name]["treatment"]
        if ctrl_vals and trt_vals:
            stratum_n = len(ctrl_vals) + len(trt_vals)
            total_paired_n += stratum_n
            paired_strata.append((stratum_name, ctrl_vals, trt_vals, stratum_n))
        else:
            coverage_rows.append(
                StratumCoverage(
                    stratum=stratum_name,
                    control_count=len(ctrl_vals),
                    treatment_count=len(trt_vals),
                    weight=0.0,
                    status="SKIPPED_MISSING_ARM",
                )
            )

    if total_control == 0 or total_treatment == 0:
        missing_arm = "treatment" if total_treatment == 0 else "control"
        return _degraded_result(
            config=config,
            status="DEGRADED_EMPTY_ARM",
            warning_reason=f"empty_{missing_arm}_arm_cannot_bootstrap",
            control_count=total_control,
            treatment_count=total_treatment,
            strata=tuple(sorted(coverage_rows, key=lambda s: s.stratum)),
        )

    if total_control < config.min_arm_samples or total_treatment < config.min_arm_samples or not paired_strata:
        return _degraded_result(
            config=config,
            status="INSUFFICIENT_SAMPLE",
            warning_reason=(
                f"insufficient_samples_control={total_control}_treatment={total_treatment}_min={config.min_arm_samples}"
            ),
            control_count=total_control,
            treatment_count=total_treatment,
            strata=tuple(sorted(coverage_rows, key=lambda s: s.stratum)),
        )

    weighted_strata: list[tuple[str, list[float], list[float], float]] = []
    for stratum_name, ctrl_vals, trt_vals, stratum_n in paired_strata:
        weight = stratum_n / float(total_paired_n)
        weighted_strata.append((stratum_name, ctrl_vals, trt_vals, weight))
        coverage_rows.append(
            StratumCoverage(
                stratum=stratum_name,
                control_count=len(ctrl_vals),
                treatment_count=len(trt_vals),
                weight=round(weight, 6),
                status="ACTIVE",
            )
        )

    point_ctrl = sum(weight * (sum(c) / len(c)) for _, c, _, weight in weighted_strata)
    point_trt = sum(weight * (sum(t) / len(t)) for _, _, t, weight in weighted_strata)
    point_abs = point_trt - point_ctrl
    denom = abs(point_ctrl)
    point_rel = (point_abs / denom) if denom > 1e-12 else 0.0

    rng = random.Random(config.seed)
    abs_draws: list[float] = []
    rel_draws: list[float] = []
    for _ in range(config.iterations):
        ctrl_mean_draw = 0.0
        trt_mean_draw = 0.0
        for _, ctrl_vals, trt_vals, weight in weighted_strata:
            nc = len(ctrl_vals)
            nt = len(trt_vals)
            c_sum = 0.0
            for _i in range(nc):
                c_sum += ctrl_vals[rng.randrange(nc)]
            t_sum = 0.0
            for _j in range(nt):
                t_sum += trt_vals[rng.randrange(nt)]
            ctrl_mean_draw += weight * (c_sum / nc)
            trt_mean_draw += weight * (t_sum / nt)
        diff = trt_mean_draw - ctrl_mean_draw
        abs_draws.append(diff)
        c_abs = abs(ctrl_mean_draw)
        rel_draws.append((diff / c_abs) if c_abs > 1e-12 else 0.0)

    abs_draws.sort()
    rel_draws.sort()
    alpha = 1.0 - config.confidence_level
    lo_q = alpha / 2.0
    hi_q = 1.0 - lo_q

    ci_lo_abs = percentile_from_sorted(abs_draws, lo_q)
    ci_hi_abs = percentile_from_sorted(abs_draws, hi_q)
    ci_lo_rel = percentile_from_sorted(rel_draws, lo_q)
    ci_hi_rel = percentile_from_sorted(rel_draws, hi_q)

    mean_rel = sum(rel_draws) / len(rel_draws)
    var_rel = sum((v - mean_rel) ** 2 for v in rel_draws) / max(1, len(rel_draws) - 1)
    boot_se = math.sqrt(max(0.0, var_rel))

    non_pos = sum(1 for v in abs_draws if v <= 0.0)
    non_neg = sum(1 for v in abs_draws if v >= 0.0)
    tail_prob = min(non_pos, non_neg) / float(len(abs_draws))
    two_sided_p = min(1.0, max(0.0, 2.0 * tail_prob))

    return BootstrapCIResult(
        status="OK",
        is_valid=True,
        seed=config.seed,
        iterations=config.iterations,
        confidence_level=config.confidence_level,
        control_count=total_control,
        treatment_count=total_treatment,
        point_absolute_lift=point_abs,
        point_relative_lift=point_rel,
        ci_lower_relative=ci_lo_rel,
        ci_upper_relative=ci_hi_rel,
        ci_lower_absolute=ci_lo_abs,
        ci_upper_absolute=ci_hi_abs,
        bootstrap_std_error=boot_se,
        two_sided_p_value=two_sided_p,
        strata=tuple(sorted(coverage_rows, key=lambda s: s.stratum)),
        warning_reason="",
    )
