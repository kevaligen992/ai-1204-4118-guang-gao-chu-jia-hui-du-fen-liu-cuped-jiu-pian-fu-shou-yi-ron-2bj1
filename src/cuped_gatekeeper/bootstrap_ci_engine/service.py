"""Service facade for stratified bootstrap confidence interval evaluation on CUPED results."""

from __future__ import annotations

from typing import Sequence

from cuped_gatekeeper.bootstrap_ci_engine.contracts import (
    BootstrapCIResult,
    BootstrapConfig,
    StratifiedArmSample,
)
from cuped_gatekeeper.bootstrap_ci_engine.stratified_bootstrap_sampler import (
    run_stratified_bootstrap,
)
from cuped_gatekeeper.cuped_variance_reducer.contracts import CupedAdjustmentResult


class BootstrapCIEngineService:
    """Evaluates deterministic stratified bootstrap confidence intervals over CUPED observations."""

    def __init__(self, default_config: BootstrapConfig | None = None) -> None:
        self.default_config = default_config or BootstrapConfig()
        self.default_config.validate()

    def evaluate_samples(
        self,
        samples: Sequence[StratifiedArmSample],
        config: BootstrapConfig | None = None,
    ) -> BootstrapCIResult:
        """Compute stratified bootstrap CI directly from StratifiedArmSample sequence."""
        active_cfg = config or self.default_config
        return run_stratified_bootstrap(samples, active_cfg)

    def evaluate_cuped_result(
        self,
        cuped_result: CupedAdjustmentResult,
        *,
        config: BootstrapConfig | None = None,
        exclude_entity_ids: frozenset[str] = frozenset(),
    ) -> BootstrapCIResult:
        """Convert CUPED adjusted observations (optionally excluding OOD entities) and compute CI."""
        samples = [
            StratifiedArmSample(
                stratum=obs.stratum,
                arm=obs.arm,
                value=obs.adjusted_y,
            )
            for obs in cuped_result.adjusted_observations
            if obs.entity_id not in exclude_entity_ids
        ]
        return self.evaluate_samples(samples, config=config)

    def verify_reproducibility(
        self,
        samples: Sequence[StratifiedArmSample],
        config: BootstrapConfig | None = None,
    ) -> bool:
        """Confirm two consecutive runs with identical seed produce bit-identical CI bounds."""
        cfg = config or self.default_config
        first = self.evaluate_samples(samples, config=cfg)
        second = self.evaluate_samples(samples, config=cfg)
        return (
            first.status == second.status
            and first.ci_lower_relative == second.ci_lower_relative
            and first.ci_upper_relative == second.ci_upper_relative
            and first.two_sided_p_value == second.two_sided_p_value
        )

    def evaluate_stratum_breakdown(
        self,
        samples: Sequence[StratifiedArmSample],
        config: BootstrapConfig | None = None,
    ) -> dict[str, BootstrapCIResult]:
        """Run isolated deterministic bootstrap CI per stratum for heterogeneous lift diagnosis."""
        cfg = config or self.default_config
        by_stratum: dict[str, list[StratifiedArmSample]] = {}
        for sample in samples:
            by_stratum.setdefault(sample.stratum, []).append(sample)
        breakdown: dict[str, BootstrapCIResult] = {}
        for idx, stratum_name in enumerate(sorted(by_stratum)):
            stratum_cfg = BootstrapConfig(
                iterations=cfg.iterations,
                confidence_level=cfg.confidence_level,
                seed=cfg.seed + idx + 1,
                min_arm_samples=max(2, cfg.min_arm_samples // 2),
            )
            breakdown[stratum_name] = run_stratified_bootstrap(by_stratum[stratum_name], stratum_cfg)
        return breakdown
