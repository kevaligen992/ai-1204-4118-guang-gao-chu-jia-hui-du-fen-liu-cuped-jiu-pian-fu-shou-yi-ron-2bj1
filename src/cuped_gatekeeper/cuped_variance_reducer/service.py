"""Service facade for CUPED variance reduction with SQLite WAL cache lineage and invalidation."""

from __future__ import annotations

from dataclasses import replace

from cuped_gatekeeper.core.ramp_wal_db import RampWalDatabase, utc_now_iso
from cuped_gatekeeper.covariate_preperiod_fit.service import CovariatePreperiodFitService
from cuped_gatekeeper.cuped_variance_reducer.contracts import (
    CupedAdjustmentResult,
    CupedEvalRequest,
)
from cuped_gatekeeper.cuped_variance_reducer.cuped_adjustment_kernel import (
    ConfigHashCupedCache,
    apply_cuped_adjustment,
    build_cuped_cache_key,
    compute_sample_fingerprint,
)


class CupedVarianceReducerService:
    """Coordinates pre-period theta fitting, CUPED adjustment, and config-hash cache invalidation."""

    def __init__(
        self,
        db: RampWalDatabase,
        preperiod_service: CovariatePreperiodFitService | None = None,
    ) -> None:
        self.db = db
        self.preperiod_service = preperiod_service or CovariatePreperiodFitService()
        self._cache = ConfigHashCupedCache()

    def _evict_stale_db_cache_meta(self, experiment_id: str, active_spec_hash: str) -> tuple[str, ...]:
        """Remove stale SQLite WAL cache rows for an experiment when covariate_spec_hash changes (TRAP-54)."""
        with self.db.transaction() as conn:
            stale_rows = conn.execute(
                """
                SELECT cache_key FROM cuped_cache_meta
                WHERE experiment_id = ? AND covariate_spec_hash != ?
                ORDER BY cache_key ASC
                """,
                (experiment_id, active_spec_hash),
            ).fetchall()
            stale_keys = tuple(str(r["cache_key"]) for r in stale_rows)
            if stale_keys:
                conn.execute(
                    "DELETE FROM cuped_cache_meta WHERE experiment_id = ? AND covariate_spec_hash != ?",
                    (experiment_id, active_spec_hash),
                )
        return stale_keys

    def _record_cache_meta(self, result: CupedAdjustmentResult) -> None:
        now_iso = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO cuped_cache_meta (
                    cache_key, experiment_id, covariate_spec_hash,
                    theta, variance_reduction_pct, adjusted_lift, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result.cache_key,
                    result.experiment_id,
                    result.covariate_spec_hash,
                    result.theta_estimate.theta,
                    result.overall_variance_reduction_pct,
                    result.adjusted_relative_lift,
                    now_iso,
                ),
            )

    def evaluate(self, request: CupedEvalRequest) -> CupedAdjustmentResult:
        """Run CUPED evaluation, reusing cache only when experiment + covariate spec + sample hash match."""
        request.covariate_spec.validate()
        sample_fp = compute_sample_fingerprint(
            request.preperiod_observations,
            request.experiment_observations,
        )
        cache_key, spec_hash = build_cuped_cache_key(
            request.experiment_id,
            request.covariate_spec,
            sample_fp,
        )
        mem_evicted = self._cache.invalidate_mismatched_spec(request.experiment_id, spec_hash)
        db_evicted = self._evict_stale_db_cache_meta(request.experiment_id, spec_hash)
        invalidated = tuple(sorted(set(mem_evicted) | set(db_evicted)))

        cached = self._cache.get(cache_key)
        if cached is not None:
            return replace(
                cached,
                cache_hit=True,
                invalidated_previous_keys=invalidated,
            )

        theta_estimate = self.preperiod_service.fit_theta(
            request.preperiod_observations,
            request.covariate_spec,
            strict_isolation=request.strict_preperiod_isolation,
        )
        result = apply_cuped_adjustment(
            experiment_id=request.experiment_id,
            experiment_observations=request.experiment_observations,
            covariate_spec=request.covariate_spec,
            theta_estimate=theta_estimate,
            transform_fn=self.preperiod_service.transform_value,
            cache_key=cache_key,
            covariate_spec_hash=spec_hash,
            invalidated_previous_keys=invalidated,
        )
        self._cache.put(result)
        self._record_cache_meta(result)
        return result

    def list_cache_metadata(self, experiment_id: str | None = None) -> list[dict[str, object]]:
        """Inspect persisted CUPED cache lineage rows in SQLite WAL."""
        if experiment_id is not None:
            return self.db.fetch_all(
                "SELECT * FROM cuped_cache_meta WHERE experiment_id = ? ORDER BY created_at DESC",
                (experiment_id,),
            )
        return self.db.fetch_all("SELECT * FROM cuped_cache_meta ORDER BY created_at DESC")

    def cache_size(self) -> int:
        return self._cache.size()
