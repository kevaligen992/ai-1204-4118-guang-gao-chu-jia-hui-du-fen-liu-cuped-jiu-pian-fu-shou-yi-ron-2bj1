"""Service layer for scheduling, querying, bucketing, and freezing canary ramp windows."""

from __future__ import annotations

from typing import Any

from cuped_gatekeeper.canary_ramp_scheduler.contracts import (
    FreezeRecord,
    RampPlanSpec,
    RampScheduleDecision,
    RampWindow,
    TrafficAllocation,
)
from cuped_gatekeeper.canary_ramp_scheduler.window_interval_allocator import (
    assert_no_window_overlap,
    assign_traffic_arm,
    validate_ramp_progression,
)
from cuped_gatekeeper.core.ramp_wal_db import RampWalDatabase, utc_now_iso


class CanaryRampSchedulerService:
    """Persists staged ad-bidding canary ramp windows in SQLite WAL with overlap guards."""

    def __init__(self, db: RampWalDatabase, default_salt: str = "bid_gatekeeper_salt_4118") -> None:
        self.db = db
        self.default_salt = default_salt

    def _row_to_window(self, row: dict[str, Any]) -> RampWindow:
        return RampWindow(
            window_id=str(row["window_id"]),
            experiment_id=str(row["experiment_id"]),
            strategy_family=str(row["strategy_family"]),
            stage_name=str(row["stage_name"]),
            traffic_pct=float(row["traffic_pct"]),
            start_ts=int(row["start_ts"]),
            end_ts=int(row["end_ts"]),
            status=str(row["status"]),
            freeze_reason=str(row["freeze_reason"]),
        )

    def list_windows(
        self,
        *,
        experiment_id: str | None = None,
        strategy_family: str | None = None,
        active_only: bool = False,
    ) -> list[RampWindow]:
        """Query persisted ramp windows filtered by experiment, strategy family, or status."""
        clauses: list[str] = []
        params: list[Any] = []
        if experiment_id is not None:
            clauses.append("experiment_id = ?")
            params.append(experiment_id)
        if strategy_family is not None:
            clauses.append("strategy_family = ?")
            params.append(strategy_family)
        if active_only:
            clauses.append("status = 'ACTIVE'")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.db.fetch_all(
            f"SELECT * FROM ramp_windows {where_sql} ORDER BY start_ts ASC, end_ts ASC, window_id ASC",
            tuple(params),
        )
        return [self._row_to_window(row) for row in rows]

    def schedule_plan(self, plan: RampPlanSpec) -> RampScheduleDecision:
        """Validate progression + effective-window overlap (TRAP-25) and persist ramp windows atomically."""
        validate_ramp_progression(plan.windows, plan.max_single_step_pct_jump)
        now_iso = utc_now_iso()
        with self.db.transaction() as conn:
            existing_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM ramp_windows WHERE strategy_family = ? AND status = 'ACTIVE'",
                    (plan.strategy_family,),
                ).fetchall()
            ]
            existing_windows = [self._row_to_window(r) for r in existing_rows]
            assert_no_window_overlap(plan.windows, existing_windows)

            for win in plan.windows:
                conn.execute(
                    """
                    INSERT INTO ramp_windows (
                        window_id, experiment_id, strategy_family, stage_name,
                        traffic_pct, start_ts, end_ts, status, freeze_reason, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        win.window_id,
                        win.experiment_id,
                        win.strategy_family,
                        win.stage_name,
                        win.traffic_pct,
                        win.start_ts,
                        win.end_ts,
                        win.status,
                        win.freeze_reason,
                        now_iso,
                    ),
                )

        total_duration = sum(w.end_ts - w.start_ts for w in plan.windows)
        max_pct = max(w.traffic_pct for w in plan.windows)
        return RampScheduleDecision(
            experiment_id=plan.experiment_id,
            strategy_family=plan.strategy_family,
            accepted=True,
            scheduled_window_ids=tuple(w.window_id for w in plan.windows),
            total_duration_seconds=total_duration,
            max_traffic_pct=max_pct,
            overlap_conflicts=(),
        )

    def allocate_request(
        self,
        experiment_id: str,
        request_key: str,
        now_ts: int,
        salt: str | None = None,
    ) -> TrafficAllocation:
        """Allocate an incoming auction request to treatment/control/holdout for the active window."""
        windows = self.list_windows(experiment_id=experiment_id, active_only=True)
        return assign_traffic_arm(
            request_key=request_key,
            experiment_id=experiment_id,
            now_ts=now_ts,
            windows=windows,
            salt=salt or self.default_salt,
        )

    def freeze_experiment_ramps(self, experiment_id: str, reason: str) -> FreezeRecord:
        """Freeze all ACTIVE ramp windows for an experiment upon rollback or emergency stop."""
        now_iso = utc_now_iso()
        with self.db.transaction() as conn:
            active_rows = conn.execute(
                "SELECT window_id FROM ramp_windows WHERE experiment_id = ? AND status = 'ACTIVE' ORDER BY start_ts ASC",
                (experiment_id,),
            ).fetchall()
            frozen_ids = tuple(str(row["window_id"]) for row in active_rows)
            if frozen_ids:
                conn.execute(
                    """
                    UPDATE ramp_windows
                    SET status = 'FROZEN', freeze_reason = ?
                    WHERE experiment_id = ? AND status = 'ACTIVE'
                    """,
                    (reason, experiment_id),
                )
        return FreezeRecord(
            experiment_id=experiment_id,
            frozen_count=len(frozen_ids),
            frozen_window_ids=frozen_ids,
            reason=reason,
            frozen_at=now_iso,
        )
