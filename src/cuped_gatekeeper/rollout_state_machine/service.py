"""Service facade for SQLite WAL optimistic-locked rollout stage transitions."""

from __future__ import annotations

from typing import Any

from cuped_gatekeeper.core.ramp_wal_db import GatekeeperError, RampWalDatabase, utc_now_iso
from cuped_gatekeeper.rollout_state_machine.contracts import (
    STAGE_TRAFFIC_DEFAULTS,
    RolloutStage,
    RolloutStateSnapshot,
    TransitionCommand,
    TransitionReceipt,
)
from cuped_gatekeeper.rollout_state_machine.optimistic_stage_fsm import (
    execute_optimistic_transition,
    resolve_next_promotion_stage,
    row_to_snapshot,
)


class RolloutStateMachineService:
    """Manages persistent rollout stages in SQLite WAL with optimistic concurrency locks (TRAP-26)."""

    def __init__(self, db: RampWalDatabase) -> None:
        self.db = db

    def initialize_rollout(
        self,
        experiment_id: str,
        strategy_family: str,
        *,
        initial_stage: RolloutStage = RolloutStage.CANARY_5,
        actor: str = "ramp_initializer",
        reason: str = "initial_canary_registration",
    ) -> RolloutStateSnapshot:
        """Create initial rollout state row at version 1 if absent, or return existing snapshot."""
        now_iso = utc_now_iso()
        traffic_pct = STAGE_TRAFFIC_DEFAULTS[initial_stage]
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM rollout_states WHERE experiment_id = ?",
                (experiment_id,),
            ).fetchone()
            if existing is not None:
                return row_to_snapshot(dict(existing))
            conn.execute(
                """
                INSERT INTO rollout_states (
                    experiment_id, strategy_family, stage, traffic_pct,
                    version, last_reason, updated_by, updated_at
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    experiment_id,
                    strategy_family,
                    initial_stage.value,
                    traffic_pct,
                    reason,
                    actor,
                    now_iso,
                ),
            )
        return RolloutStateSnapshot(
            experiment_id=experiment_id,
            strategy_family=strategy_family,
            stage=initial_stage,
            traffic_pct=traffic_pct,
            version=1,
            last_reason=reason,
            updated_by=actor,
            updated_at=now_iso,
        )

    def get_state(self, experiment_id: str) -> RolloutStateSnapshot | None:
        """Fetch current persisted rollout state snapshot for an experiment."""
        row = self.db.fetch_one(
            "SELECT * FROM rollout_states WHERE experiment_id = ?",
            (experiment_id,),
        )
        return row_to_snapshot(row) if row is not None else None

    def transition_stage(self, command: TransitionCommand) -> TransitionReceipt:
        """Commit a guarded optimistic-locked stage transition in SQLite WAL."""
        committed_at = utc_now_iso()
        with self.db.transaction() as conn:
            return execute_optimistic_transition(conn, command, committed_at)

    def trigger_rollback(
        self,
        experiment_id: str,
        *,
        expected_version: int,
        actor: str,
        reason: str,
    ) -> TransitionReceipt:
        """Transition an experiment directly to ROLLED_BACK under optimistic version check."""
        command = TransitionCommand(
            experiment_id=experiment_id,
            target_stage=RolloutStage.ROLLED_BACK,
            expected_version=expected_version,
            actor=actor,
            reason=reason,
            traffic_pct_override=0.0,
        )
        return self.transition_stage(command)

    def promote_next_stage(
        self,
        experiment_id: str,
        *,
        expected_version: int,
        actor: str,
        reason: str,
    ) -> TransitionReceipt:
        """Advance an experiment to the next ordered canary stage under optimistic version lock."""
        current = self.get_state(experiment_id)
        if current is None:
            raise GatekeeperError(f"Rollout state not found for '{experiment_id}'")
        nxt = resolve_next_promotion_stage(current.stage)
        if nxt is None:
            raise GatekeeperError(
                f"Experiment '{experiment_id}' at stage {current.stage.value} cannot be promoted further"
            )
        command = TransitionCommand(
            experiment_id=experiment_id,
            target_stage=nxt,
            expected_version=expected_version,
            actor=actor,
            reason=reason,
        )
        return self.transition_stage(command)

    def list_transitions(self, experiment_id: str) -> list[dict[str, Any]]:
        """Read ordered audit trail of stage transitions for an experiment."""
        return self.db.fetch_all(
            "SELECT * FROM rollout_transitions WHERE experiment_id = ? ORDER BY new_version ASC",
            (experiment_id,),
        )
