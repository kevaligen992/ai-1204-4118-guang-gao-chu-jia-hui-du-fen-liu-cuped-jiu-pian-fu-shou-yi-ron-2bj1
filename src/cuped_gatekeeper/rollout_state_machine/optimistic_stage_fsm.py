"""Finite-state transition graph and optimistic concurrency version guards (TRAP-26)."""

from __future__ import annotations

import hashlib
import sqlite3

from cuped_gatekeeper.core.ramp_wal_db import GatekeeperError, StaleRolloutVersionError
from cuped_gatekeeper.rollout_state_machine.contracts import (
    STAGE_TRAFFIC_DEFAULTS,
    RolloutStage,
    RolloutStateSnapshot,
    TransitionCommand,
    TransitionReceipt,
)


LEGAL_TRANSITIONS: dict[RolloutStage, frozenset[RolloutStage]] = {
    RolloutStage.DRAFT: frozenset({RolloutStage.CANARY_1, RolloutStage.PAUSED, RolloutStage.ROLLED_BACK}),
    RolloutStage.CANARY_1: frozenset({RolloutStage.CANARY_5, RolloutStage.PAUSED, RolloutStage.ROLLED_BACK}),
    RolloutStage.CANARY_5: frozenset({RolloutStage.CANARY_20, RolloutStage.PAUSED, RolloutStage.ROLLED_BACK}),
    RolloutStage.CANARY_20: frozenset({RolloutStage.CANARY_50, RolloutStage.PAUSED, RolloutStage.ROLLED_BACK}),
    RolloutStage.CANARY_50: frozenset({RolloutStage.FULL_RELEASE, RolloutStage.PAUSED, RolloutStage.ROLLED_BACK}),
    RolloutStage.FULL_RELEASE: frozenset({RolloutStage.PAUSED, RolloutStage.ROLLED_BACK}),
    RolloutStage.PAUSED: frozenset(
        {
            RolloutStage.CANARY_1,
            RolloutStage.CANARY_5,
            RolloutStage.CANARY_20,
            RolloutStage.CANARY_50,
            RolloutStage.ROLLED_BACK,
        }
    ),
    RolloutStage.ROLLED_BACK: frozenset({RolloutStage.DRAFT}),
}

NEXT_PROMOTION_STAGE: dict[RolloutStage, RolloutStage | None] = {
    RolloutStage.DRAFT: RolloutStage.CANARY_1,
    RolloutStage.CANARY_1: RolloutStage.CANARY_5,
    RolloutStage.CANARY_5: RolloutStage.CANARY_20,
    RolloutStage.CANARY_20: RolloutStage.CANARY_50,
    RolloutStage.CANARY_50: RolloutStage.FULL_RELEASE,
    RolloutStage.FULL_RELEASE: None,
    RolloutStage.PAUSED: None,
    RolloutStage.ROLLED_BACK: None,
}


def validate_stage_transition(current_stage: RolloutStage, target_stage: RolloutStage) -> None:
    """Verify target_stage is reachable from current_stage under the bidding rollout FSM."""
    allowed = LEGAL_TRANSITIONS.get(current_stage, frozenset())
    if target_stage not in allowed:
        raise GatekeeperError(
            f"Illegal rollout transition from {current_stage.value} to {target_stage.value}",
            details={
                "current_stage": current_stage.value,
                "target_stage": target_stage.value,
                "allowed_targets": sorted(s.value for s in allowed),
            },
        )


def resolve_next_promotion_stage(current_stage: RolloutStage) -> RolloutStage | None:
    """Return the next ordered canary promotion stage, or None if terminal/paused."""
    return NEXT_PROMOTION_STAGE.get(current_stage)


def build_transition_id(
    experiment_id: str,
    from_stage: RolloutStage,
    to_stage: RolloutStage,
    new_version: int,
    committed_at: str,
) -> str:
    """Generate a deterministic collision-free transition identifier."""
    raw = f"{experiment_id}|{from_stage.value}|{to_stage.value}|v{new_version}|{committed_at}"
    return "tr_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def execute_optimistic_transition(
    conn: sqlite3.Connection,
    command: TransitionCommand,
    committed_at: str,
) -> TransitionReceipt:
    """Apply an optimistic-locked stage transition inside an active SQLite WAL transaction (TRAP-26).

    Rejects stale expected_version via atomic compare-and-swap
    (`UPDATE ... WHERE experiment_id = ? AND version = ?`) before writing audit history.
    """
    command.validate()
    row = conn.execute(
        "SELECT * FROM rollout_states WHERE experiment_id = ?",
        (command.experiment_id,),
    ).fetchone()
    if row is None:
        raise GatekeeperError(
            f"Rollout state does not exist for experiment '{command.experiment_id}'",
            details={"experiment_id": command.experiment_id},
        )

    current_stage = RolloutStage(str(row["stage"]))
    actual_version = int(row["version"])
    if actual_version != command.expected_version:
        raise StaleRolloutVersionError(
            f"Optimistic lock conflict for '{command.experiment_id}': "
            f"expected version {command.expected_version}, actual version {actual_version}",
            details={
                "experiment_id": command.experiment_id,
                "expected_version": command.expected_version,
                "actual_version": actual_version,
                "current_stage": current_stage.value,
            },
        )

    validate_stage_transition(current_stage, command.target_stage)
    next_version = actual_version + 1
    next_traffic = (
        command.traffic_pct_override
        if command.traffic_pct_override is not None
        else STAGE_TRAFFIC_DEFAULTS[command.target_stage]
    )
    if command.target_stage in {RolloutStage.ROLLED_BACK, RolloutStage.PAUSED}:
        next_traffic = 0.0

    cursor = conn.execute(
        """
        UPDATE rollout_states
        SET stage = ?, traffic_pct = ?, version = ?, last_reason = ?, updated_by = ?, updated_at = ?
        WHERE experiment_id = ? AND version = ?
        """,
        (
            command.target_stage.value,
            next_traffic,
            next_version,
            command.reason,
            command.actor,
            committed_at,
            command.experiment_id,
            command.expected_version,
        ),
    )
    if cursor.rowcount != 1:
        raise StaleRolloutVersionError(
            f"Concurrent modification detected during CAS update for '{command.experiment_id}'",
            details={
                "experiment_id": command.experiment_id,
                "expected_version": command.expected_version,
            },
        )

    transition_id = build_transition_id(
        command.experiment_id,
        current_stage,
        command.target_stage,
        next_version,
        committed_at,
    )
    conn.execute(
        """
        INSERT INTO rollout_transitions (
            transition_id, experiment_id, from_stage, to_stage,
            expected_version, new_version, actor, reason, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            transition_id,
            command.experiment_id,
            current_stage.value,
            command.target_stage.value,
            command.expected_version,
            next_version,
            command.actor,
            command.reason,
            committed_at,
        ),
    )
    return TransitionReceipt(
        transition_id=transition_id,
        experiment_id=command.experiment_id,
        from_stage=current_stage,
        to_stage=command.target_stage,
        previous_version=actual_version,
        new_version=next_version,
        traffic_pct=next_traffic,
        actor=command.actor,
        reason=command.reason,
        committed_at=committed_at,
    )


def row_to_snapshot(row: dict[str, object]) -> RolloutStateSnapshot:
    """Convert a SQLite rollout_states row dictionary into an immutable RolloutStateSnapshot."""
    return RolloutStateSnapshot(
        experiment_id=str(row["experiment_id"]),
        strategy_family=str(row["strategy_family"]),
        stage=RolloutStage(str(row["stage"])),
        traffic_pct=float(row["traffic_pct"]),
        version=int(row["version"]),
        last_reason=str(row["last_reason"]),
        updated_by=str(row["updated_by"]),
        updated_at=str(row["updated_at"]),
    )
