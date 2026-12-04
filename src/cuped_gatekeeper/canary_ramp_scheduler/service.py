"""Service layer for scheduling, querying, bucketing, freezing, and ratio-upgrading canary ramps."""

from __future__ import annotations

import json
from typing import Any

from cuped_gatekeeper.canary_ramp_scheduler.contracts import (
    IN_FLIGHT_ASSIGNMENT_POLICY,
    AssignmentRecord,
    FreezeRecord,
    RatioEpoch,
    RatioUpgradeCommand,
    RatioUpgradeReceipt,
    RampPlanSpec,
    RampScheduleDecision,
    RampWindow,
    TrafficAllocation,
    VALID_CUTOVER_MODES,
    WindowClosureAudit,
)
from cuped_gatekeeper.canary_ramp_scheduler.ratio_cutover_planner import (
    build_epoch_id,
    build_successor_window_id,
    build_upgrade_id,
    classify_assignment_integrity,
    find_effective_epoch,
    plan_cutover,
    sealed_window_summary,
)
from cuped_gatekeeper.canary_ramp_scheduler.window_interval_allocator import (
    assert_no_window_overlap,
    compute_bucket_id,
    resolve_arm_for_bucket,
    validate_ramp_progression,
)
from cuped_gatekeeper.core.ramp_wal_db import (
    AssignmentNotFoundError,
    RampWalDatabase,
    UpgradeIdConflictError,
    WindowStateError,
    atomic_write_json,
    utc_now_iso,
)


class CanaryRampSchedulerService:
    """Persists staged ad-bidding canary ramp windows in SQLite WAL with overlap guards.

    Traffic ratios are materialised as immutable ``RatioEpoch`` rows.  A request is
    bucketed exactly once, at admission, and that (window, epoch, arm) grouping is
    persisted in ``request_assignments``; later ratio upgrades never regroup it.
    """

    def __init__(self, db: RampWalDatabase, default_salt: str = "bid_gatekeeper_salt_4118") -> None:
        self.db = db
        self.default_salt = default_salt

    # ------------------------------------------------------------------ windows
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
                self._insert_epoch(conn, win, created_at=now_iso)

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

    # ------------------------------------------------------------------ epochs
    def _insert_epoch(
        self,
        conn: Any,
        win: RampWindow,
        *,
        created_at: str,
        upgrade_id: str | None = None,
    ) -> RatioEpoch:
        epoch = RatioEpoch(
            epoch_id=build_epoch_id(win.window_id, upgrade_id, win.traffic_pct, win.start_ts),
            experiment_id=win.experiment_id,
            strategy_family=win.strategy_family,
            window_id=win.window_id,
            ratio_pct=win.traffic_pct,
            start_ts=win.start_ts,
            end_ts=None,
            status="OPEN",
            upgrade_id=upgrade_id,
            created_at=created_at,
        )
        conn.execute(
            """
            INSERT INTO ramp_ratio_epochs (
                epoch_id, experiment_id, strategy_family, window_id, ratio_pct,
                start_ts, end_ts, status, upgrade_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                epoch.epoch_id,
                epoch.experiment_id,
                epoch.strategy_family,
                epoch.window_id,
                epoch.ratio_pct,
                epoch.start_ts,
                epoch.end_ts,
                epoch.status,
                epoch.upgrade_id,
                epoch.created_at,
            ),
        )
        return epoch

    def _row_to_epoch(self, row: dict[str, Any]) -> RatioEpoch:
        return RatioEpoch(
            epoch_id=str(row["epoch_id"]),
            experiment_id=str(row["experiment_id"]),
            strategy_family=str(row["strategy_family"]),
            window_id=str(row["window_id"]),
            ratio_pct=float(row["ratio_pct"]),
            start_ts=int(row["start_ts"]),
            end_ts=None if row["end_ts"] is None else int(row["end_ts"]),
            status=str(row["status"]),
            upgrade_id=None if row["upgrade_id"] is None else str(row["upgrade_id"]),
            created_at=str(row["created_at"]),
        )

    def list_epochs(self, *, experiment_id: str | None = None) -> list[RatioEpoch]:
        """List effective-ratio epochs ordered by start time."""
        if experiment_id is None:
            rows = self.db.fetch_all(
                "SELECT * FROM ramp_ratio_epochs ORDER BY start_ts ASC, epoch_id ASC"
            )
        else:
            rows = self.db.fetch_all(
                "SELECT * FROM ramp_ratio_epochs WHERE experiment_id = ? ORDER BY start_ts ASC, epoch_id ASC",
                (experiment_id,),
            )
        return [self._row_to_epoch(row) for row in rows]

    def _open_epochs_for_window(self, conn: Any, window_id: str) -> list[RatioEpoch]:
        rows = conn.execute(
            "SELECT * FROM ramp_ratio_epochs WHERE window_id = ? ORDER BY start_ts ASC",
            (window_id,),
        ).fetchall()
        return [self._row_to_epoch(dict(r)) for r in rows]

    def _seal_epoch(self, conn: Any, epoch_id: str, end_ts: int) -> None:
        conn.execute(
            "UPDATE ramp_ratio_epochs SET status = 'SEALED', end_ts = ? WHERE epoch_id = ?",
            (end_ts, epoch_id),
        )

    def _epoch_covering(self, epochs: list[RatioEpoch], now_ts: int) -> RatioEpoch | None:
        open_epochs = [ep for ep in epochs if ep.status == "OPEN"]
        return find_effective_epoch(open_epochs, now_ts)

    def _ensure_epoch_for_window(self, conn: Any, window: RampWindow, now_ts: int) -> RatioEpoch:
        """Return the effective epoch of a window, materialising one only if none exists.

        Never inserts a second epoch for an already-materialised window (which would
        violate ``UNIQUE(window_id, start_ts)``): if an OPEN epoch exists but its interval
        does not cover ``now_ts`` it is still authoritative for admission.
        """
        epochs = self._open_epochs_for_window(conn, window.window_id)
        covering = self._epoch_covering(epochs, now_ts)
        if covering is not None:
            return covering
        if epochs:
            return max(epochs, key=lambda ep: (ep.start_ts, ep.created_at))
        return self._insert_epoch(conn, window, created_at=utc_now_iso())

    # ------------------------------------------------------------------ admission
    def _row_to_assignment(self, row: dict[str, Any]) -> AssignmentRecord:
        return AssignmentRecord(
            experiment_id=str(row["experiment_id"]),
            request_key=str(row["request_key"]),
            window_id=str(row["window_id"]),
            epoch_id=str(row["epoch_id"]),
            bucket_id=int(row["bucket_id"]),
            arm=str(row["arm"]),
            ratio_pct=float(row["ratio_pct"]),
            admitted_ts=int(row["admitted_ts"]),
            revenue_settled=bool(int(row["revenue_settled"])),
            revenue_amount=float(row["revenue_amount"]),
            settlement_ts=None if row["settlement_ts"] is None else int(row["settlement_ts"]),
            settled_epoch_id=None if row["settled_epoch_id"] is None else str(row["settled_epoch_id"]),
            settlement_count=int(row["settlement_count"]),
            effective_end_ts=int(row["effective_end_ts"]) if "effective_end_ts" in row else 0,
        )

    def _find_active_window_for_conn(
        self, conn: Any, experiment_id: str, now_ts: int
    ) -> RampWindow | None:
        rows = conn.execute(
            "SELECT * FROM ramp_windows WHERE experiment_id = ? AND status = 'ACTIVE' "
            "ORDER BY start_ts ASC, window_id ASC",
            (experiment_id,),
        ).fetchall()
        for row in rows:
            win = self._row_to_window(dict(row))
            if win.start_ts <= now_ts < win.end_ts:
                return win
        return None

    def _assignment_is_effective_at(self, conn: Any, rec: AssignmentRecord, now_ts: int) -> bool:
        """True while a request admitted under an epoch is still inside that epoch's lifetime.

        The admission stores the window's *original* end so an in-flight request stays
        grouped with the arm it actually bid for even after the window is split by a ratio
        upgrade.  Only after that original end (or after an explicit freeze) does a reused
        key fall back to a fresh evaluation.
        """
        if not rec.window_id:
            return rec.admitted_ts == now_ts
        rows = conn.execute(
            "SELECT * FROM ramp_windows WHERE window_id = ?", (rec.window_id,)
        ).fetchall()
        if not rows:
            return False
        win = self._row_to_window(dict(rows[0]))
        if win.status in {"FROZEN", "CANCELLED"}:
            return False
        if rec.admitted_ts < win.start_ts:
            return False
        original_end = rec.effective_end_ts if rec.effective_end_ts > 0 else win.end_ts
        return rec.admitted_ts <= now_ts < original_end

    def allocate_request(
        self,
        experiment_id: str,
        request_key: str,
        now_ts: int,
        salt: str | None = None,
    ) -> TrafficAllocation:
        """Admit an auction request once; repeated admission returns the sticky assignment.

        The first admission is a write (inside a WAL ``BEGIN IMMEDIATE`` transaction), so a
        concurrent admission or a concurrent ratio upgrade cannot produce two groupings for
        one request key.  Once persisted, the grouping is never rewritten.
        """
        used_salt = salt or self.default_salt
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM request_assignments WHERE experiment_id = ? AND request_key = ?",
                (experiment_id, request_key),
            ).fetchone()
            if existing is not None:
                rec = self._row_to_assignment(dict(existing))
                # A persisted admission is sticky: while it is still effective at now_ts,
                # retries and post-upgrade lookups return exactly this grouping and never
                # rewrite it.  A key reused after its window closed gets a non-persisted
                # fresh evaluation (the historical row is kept for reconciliation).
                if self._assignment_is_effective_at(conn, rec, now_ts):
                    return TrafficAllocation(
                        experiment_id=rec.experiment_id,
                        request_key=rec.request_key,
                        bucket_id=rec.bucket_id,
                        arm=rec.arm,
                        active_window_id=rec.window_id,
                        traffic_pct=rec.ratio_pct,
                        epoch_id=rec.epoch_id or None,
                        assignment_status="ADMITTED",
                    )
                bucket_id = compute_bucket_id(request_key, experiment_id, used_salt)
                fresh_window = self._find_active_window_for_conn(conn, experiment_id, now_ts)
                if fresh_window is None:
                    return TrafficAllocation(
                        experiment_id=experiment_id,
                        request_key=request_key,
                        bucket_id=bucket_id,
                        arm="control",
                        active_window_id=None,
                        traffic_pct=0.0,
                        epoch_id=None,
                        assignment_status="NO_ACTIVE_WINDOW",
                    )
                epoch = self._ensure_epoch_for_window(conn, fresh_window, now_ts)
                return TrafficAllocation(
                    experiment_id=experiment_id,
                    request_key=request_key,
                    bucket_id=bucket_id,
                    arm=resolve_arm_for_bucket(bucket_id, epoch.ratio_pct),
                    active_window_id=fresh_window.window_id,
                    traffic_pct=epoch.ratio_pct,
                    epoch_id=epoch.epoch_id,
                    assignment_status="ADMITTED",
                )

            window = self._find_active_window_for_conn(conn, experiment_id, now_ts)
            bucket_id = compute_bucket_id(request_key, experiment_id, used_salt)
            if window is None:
                conn.execute(
                    """
                    INSERT INTO request_assignments (
                        experiment_id, request_key, window_id, epoch_id, bucket_id, arm,
                        ratio_pct, admitted_ts, effective_end_ts, revenue_settled, revenue_amount,
                        settlement_ts, settled_epoch_id, settlement_count
                    ) VALUES (?, ?, '', '', ?, 'control', 0.0, ?, 0, 0, 0.0, NULL, NULL, 0)
                    """,
                    (experiment_id, request_key, bucket_id, now_ts),
                )
                return TrafficAllocation(
                    experiment_id=experiment_id,
                    request_key=request_key,
                    bucket_id=bucket_id,
                    arm="control",
                    active_window_id=None,
                    traffic_pct=0.0,
                    epoch_id=None,
                    assignment_status="NO_ACTIVE_WINDOW",
                )

            epoch = self._ensure_epoch_for_window(conn, window, now_ts)
            arm = resolve_arm_for_bucket(bucket_id, epoch.ratio_pct)
            conn.execute(
                """
                INSERT INTO request_assignments (
                    experiment_id, request_key, window_id, epoch_id, bucket_id, arm,
                    ratio_pct, admitted_ts, effective_end_ts, revenue_settled, revenue_amount,
                    settlement_ts, settled_epoch_id, settlement_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0.0, NULL, NULL, 0)
                """,
                (
                    experiment_id,
                    request_key,
                    window.window_id,
                    epoch.epoch_id,
                    bucket_id,
                    arm,
                    epoch.ratio_pct,
                    now_ts,
                    window.end_ts,
                ),
            )
            return TrafficAllocation(
                experiment_id=experiment_id,
                request_key=request_key,
                bucket_id=bucket_id,
                arm=arm,
                active_window_id=window.window_id,
                traffic_pct=epoch.ratio_pct,
                epoch_id=epoch.epoch_id,
                assignment_status="ADMITTED",
            )

    def get_assignment(self, experiment_id: str, request_key: str) -> AssignmentRecord | None:
        """Read the persisted admission grouping for one request key."""
        row = self.db.fetch_one(
            "SELECT * FROM request_assignments WHERE experiment_id = ? AND request_key = ?",
            (experiment_id, request_key),
        )
        return self._row_to_assignment(row) if row is not None else None

    def settle_revenue(
        self,
        experiment_id: str,
        request_key: str,
        *,
        revenue_amount: float,
        settled_ts: int,
    ) -> AssignmentRecord:
        """Settle revenue without changing the admission grouping (window/epoch/arm).

        Settlement is cumulative and replay-safe per (request_key, settled_ts): a provider
        retry with the same settlement timestamp counts once.  Revenue is attributed to the
        epoch the request was *admitted* under — the only valid attribution after a mid-window
        ratio increase.
        """
        if revenue_amount < 0.0:
            raise ValueError("revenue_amount must be non-negative")
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM request_assignments WHERE experiment_id = ? AND request_key = ?",
                (experiment_id, request_key),
            ).fetchone()
            if row is None:
                raise AssignmentNotFoundError(
                    f"No admission record for request '{request_key}' in experiment '{experiment_id}'",
                    details={"experiment_id": experiment_id, "request_key": request_key},
                )
            rec = self._row_to_assignment(dict(row))
            if rec.settlement_ts is not None and rec.settlement_ts == settled_ts:
                return rec
            conn.execute(
                """
                UPDATE request_assignments
                SET revenue_settled = 1,
                    revenue_amount = revenue_amount + ?,
                    settlement_ts = ?,
                    settled_epoch_id = epoch_id,
                    settlement_count = settlement_count + 1
                WHERE experiment_id = ? AND request_key = ?
                """,
                (revenue_amount, settled_ts, experiment_id, request_key),
            )
            updated = conn.execute(
                "SELECT * FROM request_assignments WHERE experiment_id = ? AND request_key = ?",
                (experiment_id, request_key),
            ).fetchone()
            return self._row_to_assignment(dict(updated))

    # ------------------------------------------------------------------ upgrade
    def _row_to_receipt(self, row: dict[str, Any], upgrade_status: str) -> RatioUpgradeReceipt:
        return RatioUpgradeReceipt(
            upgrade_id=str(row["upgrade_id"]),
            experiment_id=str(row["experiment_id"]),
            idempotency_key=str(row["idempotency_key"]),
            fingerprint=str(row["fingerprint"]),
            upgrade_status=upgrade_status,
            cutover_mode=str(row["cutover_mode"]),
            previous_ratio_pct=float(row["previous_ratio_pct"]),
            new_ratio_pct=float(row["new_ratio_pct"]),
            cutover_ts=int(row["cutover_ts"]),
            sealed_window_id=None if row["sealed_window_id"] is None else str(row["sealed_window_id"]),
            sealed_epoch_id=None if row["sealed_epoch_id"] is None else str(row["sealed_epoch_id"]),
            sealed_window_counts=json.loads(str(row["sealed_window_counts_json"])),
            successor_window_id=None if row["successor_window_id"] is None else str(row["successor_window_id"]),
            successor_epoch_id=None if row["successor_epoch_id"] is None else str(row["successor_epoch_id"]),
            affected_in_flight_assignments=int(row["affected_in_flight_assignments"]),
            in_flight_policy=str(row["in_flight_policy"]),
            requested_at_ts=int(row["requested_at_ts"]),
            actor=str(row["actor"]),
            reason=str(row["reason"]),
            created_at=str(row["created_at"]),
        )

    def upgrade_ratio(
        self,
        command: RatioUpgradeCommand,
        *,
        export_dir: str | None = None,
    ) -> RatioUpgradeReceipt:
        """Raise an experiment's effective ratio with exactly one idempotent effective version.

        Persistence contract:
          * the upgrade row is guarded by ``UNIQUE(experiment_id, idempotency_key)``; the loser
            of a concurrent race re-reads and replays the winner's receipt,
          * window/epoch mutation happens inside the same ``BEGIN IMMEDIATE`` transaction, so a
            crash cannot leave a half-applied upgrade,
          * every retry (interrupt-recover) with the same key replays the stored receipt instead
            of applying a second version; a reused key with a different payload is rejected.
        """
        command.validate()
        upgrade_id = build_upgrade_id(command.experiment_id, command.idempotency_key)
        fingerprint = command.payload_fingerprint()
        now_iso = utc_now_iso()

        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM ramp_ratio_upgrades WHERE upgrade_id = ? "
                "OR (experiment_id = ? AND idempotency_key = ?)",
                (upgrade_id, command.experiment_id, command.idempotency_key),
            ).fetchone()
            if existing is not None:
                row = dict(existing)
                if str(row["fingerprint"]) != fingerprint:
                    raise UpgradeIdConflictError(
                        f"Idempotency key '{command.idempotency_key}' was already used for a different "
                        "ratio-upgrade payload",
                        details={
                            "experiment_id": command.experiment_id,
                            "idempotency_key": command.idempotency_key,
                            "existing_fingerprint": str(row["fingerprint"]),
                            "incoming_fingerprint": fingerprint,
                            "committed_upgrade_id": str(row["upgrade_id"]),
                        },
                    )
                return self._row_to_receipt(row, "REPLAYED")

            windows = [
                self._row_to_window(dict(r))
                for r in conn.execute(
                    "SELECT * FROM ramp_windows WHERE experiment_id = ? AND status = 'ACTIVE' "
                    "ORDER BY start_ts ASC, window_id ASC",
                    (command.experiment_id,),
                ).fetchall()
            ]
            epochs = [
                self._row_to_epoch(dict(r))
                for r in conn.execute(
                    "SELECT * FROM ramp_ratio_epochs WHERE experiment_id = ? ORDER BY start_ts ASC",
                    (command.experiment_id,),
                ).fetchall()
            ]
            plan = plan_cutover(
                experiment_id=command.experiment_id,
                target_pct=command.target_traffic_pct,
                requested_at_ts=command.requested_at_ts,
                cutover_policy=command.cutover_policy,
                windows=windows,
                epochs=epochs,
            )
            assert plan.mode in VALID_CUTOVER_MODES

            win = plan.effective_window
            applied_ratio = plan.immediate_ratio_pct
            previous_ratio = plan.current_epoch.ratio_pct if plan.current_epoch is not None else win.traffic_pct
            sealed_window_id: str | None = None
            sealed_epoch_id: str | None = None
            sealed_counts: dict[str, Any] = {}
            successor_window: RampWindow | None = None
            successor_epoch: RatioEpoch | None = None

            if plan.apply_in_place:
                # The window has admitted no traffic yet: raise its ratio before its start.
                # The placeholder epoch created by schedule_plan has no admissions, so it is
                # removed rather than left as a competing effective version.
                if plan.current_epoch is not None:
                    conn.execute(
                        "DELETE FROM ramp_ratio_epochs WHERE epoch_id = ?",
                        (plan.current_epoch.epoch_id,),
                    )
                conn.execute(
                    "UPDATE ramp_windows SET traffic_pct = ? WHERE window_id = ?",
                    (applied_ratio, win.window_id),
                )
                upgraded_window = RampWindow(
                    window_id=win.window_id,
                    experiment_id=win.experiment_id,
                    strategy_family=win.strategy_family,
                    stage_name=win.stage_name,
                    traffic_pct=applied_ratio,
                    start_ts=win.start_ts,
                    end_ts=win.end_ts,
                    status=win.status,
                    freeze_reason=win.freeze_reason,
                )
                successor_epoch = self._insert_epoch(
                    conn, upgraded_window, created_at=now_iso, upgrade_id=upgrade_id
                )
            else:
                if plan.mode == "DEFER_TO_SCHEDULED_SUCCESSOR" and plan.successor_window is not None:
                    successor_window = plan.successor_window
                    # The scheduled successor already has an unstarted OPEN epoch with a ratio
                    # that satisfies the target; reference it instead of competing with it.
                    supersede = [
                        ep
                        for ep in self._open_epochs_for_window(conn, successor_window.window_id)
                        if ep.start_ts == successor_window.start_ts
                    ]
                    for ep in supersede:
                        conn.execute("DELETE FROM ramp_ratio_epochs WHERE epoch_id = ?", (ep.epoch_id,))
                    rescheduled = RampWindow(
                        window_id=successor_window.window_id,
                        experiment_id=successor_window.experiment_id,
                        strategy_family=successor_window.strategy_family,
                        stage_name=successor_window.stage_name,
                        traffic_pct=max(successor_window.traffic_pct, command.target_traffic_pct),
                        start_ts=successor_window.start_ts,
                        end_ts=successor_window.end_ts,
                        status=successor_window.status,
                        freeze_reason=successor_window.freeze_reason,
                    )
                    conn.execute(
                        "UPDATE ramp_windows SET traffic_pct = ? WHERE window_id = ?",
                        (rescheduled.traffic_pct, rescheduled.window_id),
                    )
                    successor_window = rescheduled
                else:
                    original_duration = max(1, win.end_ts - win.start_ts)
                    successor_end = (
                        win.end_ts
                        if plan.mode == "EXPEDITE_SPLIT_OPEN_WINDOW"
                        else plan.cutover_ts + original_duration
                    )
                    successor_window = RampWindow(
                        window_id=build_successor_window_id(win.window_id, upgrade_id),
                        experiment_id=win.experiment_id,
                        strategy_family=win.strategy_family,
                        stage_name=win.stage_name,
                        traffic_pct=applied_ratio,
                        start_ts=plan.cutover_ts,
                        end_ts=successor_end,
                        status="ACTIVE",
                    )
                    # For a deferral the successor starts at the current window's natural
                    # end_ts, so it does not overlap; expedited splits start at an interior
                    # point and shorten the old window below.
                    assert_no_window_overlap(
                        [successor_window],
                        [
                            w
                            for w in windows
                            if w.window_id != win.window_id and w.status == "ACTIVE"
                        ],
                    )
                    conn.execute(
                        """
                        INSERT INTO ramp_windows (
                            window_id, experiment_id, strategy_family, stage_name,
                            traffic_pct, start_ts, end_ts, status, freeze_reason, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            successor_window.window_id,
                            successor_window.experiment_id,
                            successor_window.strategy_family,
                            successor_window.stage_name,
                            successor_window.traffic_pct,
                            successor_window.start_ts,
                            successor_window.end_ts,
                            successor_window.status,
                            successor_window.freeze_reason,
                            now_iso,
                        ),
                    )
                # The old window's stored ratio is never rewritten by an upgrade.  Only its
                # effective end moves (expedited split) or stays at its natural boundary
                # (deferral).  An expedited split closes the window *now*; a deferral only
                # records the planned boundary so the window keeps admitting traffic until then.
                applied_now = plan.cutover_ts <= command.requested_at_ts
                sealed_window_id = win.window_id
                if applied_now:
                    conn.execute(
                        "UPDATE ramp_windows SET end_ts = ?, status = 'COMPLETED' WHERE window_id = ?",
                        (plan.cutover_ts, win.window_id),
                    )
                    if plan.current_epoch is not None:
                        self._seal_epoch(conn, plan.current_epoch.epoch_id, plan.cutover_ts)
                        sealed_epoch_id = plan.current_epoch.epoch_id
                else:
                    # Future boundary: bound the epoch's lifetime without closing it yet.
                    if plan.current_epoch is not None:
                        conn.execute(
                            "UPDATE ramp_ratio_epochs SET end_ts = ? WHERE epoch_id = ?",
                            (plan.cutover_ts, plan.current_epoch.epoch_id),
                        )
                        sealed_epoch_id = plan.current_epoch.epoch_id
                successor_epoch = self._insert_epoch(
                    conn, successor_window, created_at=now_iso, upgrade_id=upgrade_id
                )

            in_flight = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM request_assignments "
                    "WHERE experiment_id = ? AND revenue_settled = 0 AND window_id != ''",
                    (command.experiment_id,),
                ).fetchone()["c"]
            )
            if sealed_window_id is not None:
                assignments = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM request_assignments WHERE window_id = ?",
                        (sealed_window_id,),
                    ).fetchall()
                ]
                sealed_counts = sealed_window_summary(assignments, window_id=sealed_window_id)

            conn.execute(
                """
                INSERT INTO ramp_ratio_upgrades (
                    upgrade_id, experiment_id, idempotency_key, fingerprint, cutover_mode,
                    previous_ratio_pct, new_ratio_pct, cutover_ts,
                    sealed_window_id, sealed_epoch_id, sealed_window_counts_json,
                    successor_window_id, successor_epoch_id,
                    affected_in_flight_assignments, in_flight_policy,
                    requested_at_ts, actor, reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    upgrade_id,
                    command.experiment_id,
                    command.idempotency_key,
                    fingerprint,
                    plan.mode,
                    previous_ratio,
                    applied_ratio,
                    plan.cutover_ts,
                    sealed_window_id,
                    sealed_epoch_id,
                    json.dumps(sealed_counts, sort_keys=True, ensure_ascii=False),
                    successor_window.window_id if successor_window is not None else None,
                    successor_epoch.epoch_id if successor_epoch is not None else None,
                    in_flight,
                    IN_FLIGHT_ASSIGNMENT_POLICY,
                    command.requested_at_ts,
                    command.actor,
                    command.reason,
                    now_iso,
                ),
            )
            receipt = RatioUpgradeReceipt(
                upgrade_id=upgrade_id,
                experiment_id=command.experiment_id,
                idempotency_key=command.idempotency_key,
                fingerprint=fingerprint,
                upgrade_status="APPLIED",
                cutover_mode=plan.mode,
                previous_ratio_pct=previous_ratio,
                new_ratio_pct=applied_ratio,
                cutover_ts=plan.cutover_ts,
                sealed_window_id=sealed_window_id,
                sealed_epoch_id=sealed_epoch_id,
                sealed_window_counts=sealed_counts,
                successor_window_id=successor_window.window_id if successor_window is not None else None,
                successor_epoch_id=successor_epoch.epoch_id if successor_epoch is not None else None,
                affected_in_flight_assignments=in_flight,
                in_flight_policy=IN_FLIGHT_ASSIGNMENT_POLICY,
                requested_at_ts=command.requested_at_ts,
                actor=command.actor,
                reason=command.reason,
                created_at=now_iso,
            )
            if export_dir is not None:
                atomic_write_json(
                    f"{export_dir}/{command.experiment_id}_{upgrade_id}.json",
                    {
                        "receipt": receipt.to_dict(),
                        "rationale": plan.rationale,
                        "goal_delay_seconds": plan.goal_delay_seconds,
                        "immediate_ratio_pct": plan.immediate_ratio_pct,
                    },
                )
        return receipt

    def find_upgrade_by_key(self, experiment_id: str, idempotency_key: str) -> RatioUpgradeReceipt | None:
        """Look up a committed upgrade receipt by its idempotency key (recovery path)."""
        row = self.db.fetch_one(
            "SELECT * FROM ramp_ratio_upgrades WHERE experiment_id = ? AND idempotency_key = ?",
            (experiment_id, idempotency_key),
        )
        return self._row_to_receipt(row, "REPLAYED") if row is not None else None

    # ------------------------------------------------------------------ closure audit
    def audit_window_closure(self, window_id: str) -> WindowClosureAudit:
        """Reconcile a window that ended before an upgrade; its grouping/counts are read-only.

        Every counter is recomputed from immutable ``request_assignments`` and
        ``ramp_ratio_epochs`` rows; the audit proves no later upgrade rewrote them.
        """
        rows = self.db.fetch_all("SELECT * FROM ramp_windows WHERE window_id = ?", (window_id,))
        if not rows:
            raise WindowStateError(f"Unknown ramp window '{window_id}'", details={"window_id": window_id})
        win = self._row_to_window(rows[0])
        epochs = [
            self._row_to_epoch(r)
            for r in self.db.fetch_all(
                "SELECT * FROM ramp_ratio_epochs WHERE window_id = ? ORDER BY start_ts ASC",
                (window_id,),
            )
        ]
        assignments = self.db.fetch_all(
            "SELECT * FROM request_assignments WHERE window_id = ?", (window_id,)
        )
        touching_upgrades = sorted(
            str(r["upgrade_id"])
            for r in self.db.fetch_all(
                "SELECT * FROM ramp_ratio_upgrades WHERE sealed_window_id = ? OR successor_window_id = ?",
                (window_id, window_id),
            )
        )
        upgrades_for_experiment = self.db.fetch_all(
            "SELECT upgrade_id, sealed_window_id, cutover_ts, requested_at_ts "
            "FROM ramp_ratio_upgrades WHERE experiment_id = ?",
            (win.experiment_id,),
        )

        initial_epochs = [ep for ep in epochs if ep.upgrade_id is None]
        authoritative = initial_epochs[0] if initial_epochs else (epochs[0] if epochs else None)

        by_arm: dict[str, int] = {}
        accounted = 0
        for row in assignments:
            arm = str(row["arm"])
            by_arm[arm] = by_arm.get(arm, 0) + 1
            if int(row["revenue_settled"]) != 0 or int(row["settlement_count"]) > 0:
                accounted += 1
        total = sum(by_arm.values())

        sticky_ok, regroup_violations = classify_assignment_integrity(assignments)
        # Overridden == an upgrade wrote a ratio epoch onto this window that differs from
        # the window's original epoch, or a settled request left its admission epoch.
        override_detected = any(
            ep.upgrade_id not in (None, "") and authoritative is not None and ep.ratio_pct != authoritative.ratio_pct
            for ep in epochs
        )
        # Sealed-by-upgrade windows were closed *at* the cutover instant, not before it.
        sealed_by_upgrade = any(str(u["sealed_window_id"]) == window_id for u in upgrades_for_experiment)
        # A window closed before an upgrade if its half-open interval had already ended by
        # the upgrade request time and the upgrade did not itself split it.
        closed_before_upgrade = bool(upgrades_for_experiment) and not sealed_by_upgrade and any(
            win.end_ts <= int(u["requested_at_ts"]) for u in upgrades_for_experiment
        )

        if override_detected or regroup_violations:
            audit_status = "UPGRADE_OVERRODE_CLOSED_WINDOW"
        elif total == 0:
            audit_status = "CLOSED_EMPTY_WINDOW"
        elif accounted == total:
            audit_status = "CLOSED_FULLY_ACCOUNTED"
        else:
            audit_status = "CLOSED_PARTIALLY_ACCOUNTED"

        return WindowClosureAudit(
            window_id=window_id,
            experiment_id=win.experiment_id,
            audit_status=audit_status,
            start_ts=win.start_ts,
            end_ts=win.end_ts,
            window_status=win.status,
            closed_before_upgrade=closed_before_upgrade,
            authoritative_epoch_id=authoritative.epoch_id if authoritative is not None else None,
            authoritative_ratio_pct=authoritative.ratio_pct if authoritative is not None else None,
            ratio_overridden_by_upgrade=override_detected or not sticky_ok,
            assignment_counts=by_arm,
            assignment_total=total,
            accounted_total=accounted,
            fully_accounted=fully_accounted(total, accounted),
            upgrade_ids_touching_window=tuple(touching_upgrades),
            epoch_snapshot=tuple(ep.to_dict() for ep in epochs),
        )

    # ------------------------------------------------------------------ freeze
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
                conn.execute(
                    "UPDATE ramp_ratio_epochs SET status = 'SEALED' "
                    "WHERE experiment_id = ? AND status = 'OPEN'",
                    (experiment_id,),
                )
        return FreezeRecord(
            experiment_id=experiment_id,
            frozen_count=len(frozen_ids),
            frozen_window_ids=frozen_ids,
            reason=reason,
            frozen_at=now_iso,
        )


def fully_accounted(total: int, accounted: int) -> bool:
    """A window is fully accounted when it admitted traffic and every admission is settled."""
    return total > 0 and accounted == total
