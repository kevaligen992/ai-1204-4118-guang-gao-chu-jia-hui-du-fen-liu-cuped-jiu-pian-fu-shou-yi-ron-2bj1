"""Data contracts for canary rollout stage states and optimistic-locked transitions."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any


class RolloutStage(str, Enum):
    """Lifecycle stages for an ad-bidding strategy canary rollout."""

    DRAFT = "DRAFT"
    CANARY_1 = "CANARY_1"
    CANARY_5 = "CANARY_5"
    CANARY_20 = "CANARY_20"
    CANARY_50 = "CANARY_50"
    FULL_RELEASE = "FULL_RELEASE"
    PAUSED = "PAUSED"
    ROLLED_BACK = "ROLLED_BACK"


STAGE_TRAFFIC_DEFAULTS: dict[RolloutStage, float] = {
    RolloutStage.DRAFT: 0.0,
    RolloutStage.CANARY_1: 1.0,
    RolloutStage.CANARY_5: 5.0,
    RolloutStage.CANARY_20: 20.0,
    RolloutStage.CANARY_50: 50.0,
    RolloutStage.FULL_RELEASE: 100.0,
    RolloutStage.PAUSED: 0.0,
    RolloutStage.ROLLED_BACK: 0.0,
}


@dataclass(frozen=True)
class RolloutStateSnapshot:
    """Persisted rollout stage state row carrying monotonic optimistic lock version."""

    experiment_id: str
    strategy_family: str
    stage: RolloutStage
    traffic_pct: float
    version: int
    last_reason: str
    updated_by: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["stage"] = self.stage.value
        return data


@dataclass(frozen=True)
class TransitionCommand:
    """Optimistic-locked command requesting a rollout stage transition."""

    experiment_id: str
    target_stage: RolloutStage
    expected_version: int
    actor: str
    reason: str
    traffic_pct_override: float | None = None

    def validate(self) -> None:
        if not self.experiment_id.strip():
            raise ValueError("experiment_id must be non-empty")
        if self.expected_version < 1:
            raise ValueError("expected_version must be >= 1")
        if not self.actor.strip() or not self.reason.strip():
            raise ValueError("actor and reason must be non-empty")
        if self.traffic_pct_override is not None and not (0.0 <= self.traffic_pct_override <= 100.0):
            raise ValueError("traffic_pct_override must lie in [0, 100]")

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["target_stage"] = self.target_stage.value
        return data


@dataclass(frozen=True)
class TransitionReceipt:
    """Immutable receipt returned after a committed rollout stage transition."""

    transition_id: str
    experiment_id: str
    from_stage: RolloutStage
    to_stage: RolloutStage
    previous_version: int
    new_version: int
    traffic_pct: float
    actor: str
    reason: str
    committed_at: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["from_stage"] = self.from_stage.value
        data["to_stage"] = self.to_stage.value
        return data
