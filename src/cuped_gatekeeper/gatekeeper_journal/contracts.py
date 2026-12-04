"""Data contracts for tamper-evident gatekeeper verdict journaling and cross-module propagation."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class GatekeeperVerdictRecord:
    """Persisted hash-chained audit record capturing a promotion, hold, or rollback verdict."""

    verdict_id: str
    experiment_id: str
    strategy_family: str
    action: str
    from_stage: str
    to_stage: str
    rollout_version: int
    frozen_windows: int
    adjusted_lift: float
    ci_lower: float | None
    ci_upper: float | None
    ood_quarantined: int
    prev_hash: str
    entry_hash: str
    created_at: str
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict_id": self.verdict_id,
            "experiment_id": self.experiment_id,
            "strategy_family": self.strategy_family,
            "action": self.action,
            "from_stage": self.from_stage,
            "to_stage": self.to_stage,
            "rollout_version": self.rollout_version,
            "frozen_windows": self.frozen_windows,
            "adjusted_lift": round(self.adjusted_lift, 6),
            "ci_lower": None if self.ci_lower is None else round(self.ci_lower, 6),
            "ci_upper": None if self.ci_upper is None else round(self.ci_upper, 6),
            "ood_quarantined": self.ood_quarantined,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "created_at": self.created_at,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class PropagationOutcome:
    """Aggregate result of propagating a breaker verdict across FSM, ramp scheduler, and journal."""

    verdict: GatekeeperVerdictRecord
    state_transitioned: bool
    ramps_frozen: bool
    frozen_window_ids: tuple[str, ...]
    manifest_path: str | None
    rollback_command: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict.to_dict(),
            "state_transitioned": self.state_transitioned,
            "ramps_frozen": self.ramps_frozen,
            "frozen_window_ids": list(self.frozen_window_ids),
            "manifest_path": self.manifest_path,
            "rollback_command": self.rollback_command,
        }


@dataclass(frozen=True)
class JournalQueryFilter:
    """Filter criteria for querying persisted gatekeeper verdict records."""

    experiment_id: str | None = None
    action: str | None = None
    limit: int = 50

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AuditChainVerification:
    """Integrity verification summary over the hash-chained gatekeeper verdict journal."""

    total_entries: int
    chain_valid: bool
    broken_verdict_ids: tuple[str, ...]
    head_hash: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
