"""CUPED adjustment math kernel and config-hash keyed cache invalidation engine (TRAP-54)."""

from __future__ import annotations

import hashlib
import math
from typing import Callable, Sequence

from cuped_gatekeeper.core.ramp_wal_db import canonical_config_hash
from cuped_gatekeeper.covariate_preperiod_fit.contracts import (
    AuctionObservation,
    PreperiodCovariateSpec,
    ThetaEstimate,
)
from cuped_gatekeeper.cuped_variance_reducer.contracts import (
    AdjustedArmMetrics,
    AdjustedObservation,
    CupedAdjustmentResult,
)


def _welford_mean_var(values: Sequence[float]) -> tuple[float, float]:
    """Numerically stable one-pass mean and unbiased sample variance."""
    n = 0
    mean = 0.0
    m2 = 0.0
    for val in values:
        n += 1
        delta = val - mean
        mean += delta / n
        delta2 = val - mean
        m2 += delta * delta2
    if n == 0:
        return 0.0, 0.0
    if n == 1:
        return mean, 0.0
    return mean, max(0.0, m2 / float(n - 1))


def compute_sample_fingerprint(
    preperiod_obs: Sequence[AuctionObservation],
    experiment_obs: Sequence[AuctionObservation],
) -> str:
    """Digest observation identities and numeric payloads to detect sample mutations."""
    hasher = hashlib.sha256()
    for tag, group in (("pre", preperiod_obs), ("exp", experiment_obs)):
        hasher.update(tag.encode("ascii"))
        for obs in group:
            row_sig = (
                f"|{obs.entity_id}:{obs.stratum}:{obs.arm}:{obs.window_phase}:"
                f"{obs.obs_ts}:{obs.covariate_x:.10g}:{obs.outcome_y:.10g}:{obs.spend:.10g}"
            )
            hasher.update(row_sig.encode("utf-8"))
    return hasher.hexdigest()[:24]


def build_cuped_cache_key(
    experiment_id: str,
    covariate_spec: PreperiodCovariateSpec,
    sample_fingerprint: str,
) -> tuple[str, str]:
    """Build deterministic (cache_key, covariate_spec_hash) bound to covariate spec & sample digest (TRAP-54).

    Any modification to covariate_name, covariate_version, transform_mode, winsor_cap,
    experiment_start_ts, or sample data yields a distinct cache_key and invalidates stale entries.
    """
    spec_hash = canonical_config_hash(covariate_spec.to_dict())
    key_payload = {
        "experiment_id": experiment_id,
        "covariate_spec_hash": spec_hash,
        "sample_fingerprint": sample_fingerprint,
    }
    cache_key = canonical_config_hash(key_payload)
    return cache_key, spec_hash


def summarize_arm(arm: str, rows: Sequence[AdjustedObservation]) -> AdjustedArmMetrics:
    """Compute raw and CUPED-adjusted mean/variance and reduction percentage for one arm."""
    if not rows:
        return AdjustedArmMetrics(
            arm=arm,
            sample_count=0,
            raw_mean=0.0,
            raw_variance=0.0,
            adjusted_mean=0.0,
            adjusted_variance=0.0,
            mean_spend=0.0,
            mean_ecpm=0.0,
            variance_reduction_pct=0.0,
        )
    raw_vals = [r.raw_y for r in rows]
    adj_vals = [r.adjusted_y for r in rows]
    raw_mean, raw_var = _welford_mean_var(raw_vals)
    adj_mean, adj_var = _welford_mean_var(adj_vals)
    mean_spend = sum(r.spend for r in rows) / len(rows)
    mean_ecpm = sum(r.ecpm for r in rows) / len(rows)
    if raw_var > 1e-15:
        vr_pct = ((raw_var - adj_var) / raw_var) * 100.0
    else:
        vr_pct = 0.0
    return AdjustedArmMetrics(
        arm=arm,
        sample_count=len(rows),
        raw_mean=raw_mean,
        raw_variance=raw_var,
        adjusted_mean=adj_mean,
        adjusted_variance=adj_var,
        mean_spend=mean_spend,
        mean_ecpm=mean_ecpm,
        variance_reduction_pct=vr_pct,
    )


def apply_cuped_adjustment(
    experiment_id: str,
    experiment_observations: Sequence[AuctionObservation],
    covariate_spec: PreperiodCovariateSpec,
    theta_estimate: ThetaEstimate,
    transform_fn: Callable[[float, PreperiodCovariateSpec], float],
    *,
    cache_key: str,
    covariate_spec_hash: str,
    invalidated_previous_keys: tuple[str, ...],
) -> CupedAdjustmentResult:
    """Compute CUPED-adjusted outcomes using pooled experiment covariate mean and pre-period theta."""
    exp_rows = [
        obs for obs in experiment_observations
        if obs.window_phase == "experiment" and obs.arm in {"control", "treatment"}
    ]
    for obs in exp_rows:
        obs.validate()

    transformed_xs = [transform_fn(obs.covariate_x, covariate_spec) for obs in exp_rows]
    # Pooled experiment covariate mean preserves unbiasedness of treatment-control difference.
    if transformed_xs:
        pooled_mean_x, _ = _welford_mean_var(transformed_xs)
    else:
        pooled_mean_x = theta_estimate.preperiod_mean_x

    adjusted_rows: list[AdjustedObservation] = []
    for obs, tx in zip(exp_rows, transformed_xs):
        adj_y = obs.outcome_y - theta_estimate.theta * (tx - pooled_mean_x)
        adjusted_rows.append(
            AdjustedObservation(
                entity_id=obs.entity_id,
                stratum=obs.stratum,
                arm=obs.arm,
                raw_y=obs.outcome_y,
                transformed_x=tx,
                adjusted_y=adj_y,
                spend=obs.spend,
                ecpm=obs.ecpm,
            )
        )

    control_rows = [r for r in adjusted_rows if r.arm == "control"]
    treatment_rows = [r for r in adjusted_rows if r.arm == "treatment"]
    control_metrics = summarize_arm("control", control_rows)
    treatment_metrics = summarize_arm("treatment", treatment_rows)

    raw_abs_lift = treatment_metrics.raw_mean - control_metrics.raw_mean
    adj_abs_lift = treatment_metrics.adjusted_mean - control_metrics.adjusted_mean

    baseline_raw = abs(control_metrics.raw_mean)
    raw_rel_lift = (raw_abs_lift / baseline_raw) if baseline_raw > 1e-12 else 0.0
    baseline_adj = abs(control_metrics.adjusted_mean)
    adj_rel_lift = (adj_abs_lift / baseline_adj) if baseline_adj > 1e-12 else 0.0

    se_raw_sq = 0.0
    se_adj_sq = 0.0
    if control_metrics.sample_count > 1 and treatment_metrics.sample_count > 1:
        se_raw_sq = (
            control_metrics.raw_variance / control_metrics.sample_count
            + treatment_metrics.raw_variance / treatment_metrics.sample_count
        )
        se_adj_sq = (
            control_metrics.adjusted_variance / control_metrics.sample_count
            + treatment_metrics.adjusted_variance / treatment_metrics.sample_count
        )
    adj_se = math.sqrt(max(0.0, se_adj_sq))
    z_score = (adj_abs_lift / adj_se) if adj_se > 1e-12 else 0.0
    if se_raw_sq > 1e-15:
        overall_vr_pct = ((se_raw_sq - se_adj_sq) / se_raw_sq) * 100.0
    else:
        overall_vr_pct = 0.0

    return CupedAdjustmentResult(
        experiment_id=experiment_id,
        cache_key=cache_key,
        covariate_spec_hash=covariate_spec_hash,
        cache_hit=False,
        invalidated_previous_keys=invalidated_previous_keys,
        theta_estimate=theta_estimate,
        control_metrics=control_metrics,
        treatment_metrics=treatment_metrics,
        raw_absolute_lift=raw_abs_lift,
        raw_relative_lift=raw_rel_lift,
        adjusted_absolute_lift=adj_abs_lift,
        adjusted_relative_lift=adj_rel_lift,
        adjusted_std_error=adj_se,
        z_score=z_score,
        overall_variance_reduction_pct=overall_vr_pct,
        adjusted_observations=tuple(adjusted_rows),
    )


class ConfigHashCupedCache:
    """In-memory CUPED result cache indexed by config-hash with automatic experiment-level invalidation (TRAP-54)."""

    def __init__(self) -> None:
        self._entries: dict[str, CupedAdjustmentResult] = {}
        self._experiment_keys: dict[str, set[str]] = {}

    def get(self, cache_key: str) -> CupedAdjustmentResult | None:
        return self._entries.get(cache_key)

    def invalidate_mismatched_spec(self, experiment_id: str, active_spec_hash: str) -> tuple[str, ...]:
        """Evict cached CUPED entries for the same experiment whose covariate_spec_hash is stale."""
        keys = set(self._experiment_keys.get(experiment_id, set()))
        evicted: list[str] = []
        for key in sorted(keys):
            entry = self._entries.get(key)
            if entry is not None and entry.covariate_spec_hash != active_spec_hash:
                self._entries.pop(key, None)
                self._experiment_keys[experiment_id].discard(key)
                evicted.append(key)
        return tuple(evicted)

    def put(self, result: CupedAdjustmentResult) -> None:
        self._entries[result.cache_key] = result
        self._experiment_keys.setdefault(result.experiment_id, set()).add(result.cache_key)

    def size(self) -> int:
        return len(self._entries)
