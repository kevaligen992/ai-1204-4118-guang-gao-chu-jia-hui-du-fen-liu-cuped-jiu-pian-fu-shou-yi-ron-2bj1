"""Data contracts for staged ad bidding canary ramp scheduling and traffic bucketing."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


VALID_WINDOW_STATUSES: frozenset[str] = frozenset({"ACTIVE", "FROZEN", "COMPLETED", "CANCELLED"})


@dataclass(frozen=True)
class RampWindow:
    """Single half-open effective time window [start_ts, end_ts) for a canary ramp stage."""

    window_id: str
    experiment_id: str
    strategy_family: str
    stage_name: str
    traffic_pct: float
    start_ts: int
    end_ts: int
    status: str = "ACTIVE"
    freeze_reason: str = ""

    def validate(self) -> None:
        if not self.window_id.strip():
            raise ValueError("window_id must be non-empty")
        if not self.experiment_id.strip() or not self.strategy_family.strip():
            raise ValueError("experiment_id and strategy_family must be non-empty")
        if not (0.0 < self.traffic_pct <= 100.0):
            raise ValueError(f"traffic_pct must lie in (0, 100], got {self.traffic_pct}")
        if self.end_ts <= self.start_ts:
            raise ValueError(f"end_ts ({self.end_ts}) must be strictly greater than start_ts ({self.start_ts})")
        if self.status not in VALID_WINDOW_STATUSES:
            raise ValueError(f"Unsupported ramp window status: {self.status}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RampPlanSpec:
    """Batch request to register one or more staged traffic windows for a bidding experiment."""

    experiment_id: str
    strategy_family: str
    windows: tuple[RampWindow, ...]
    salt: str = "bid_gatekeeper_salt_4118"
    max_single_step_pct_jump: float = 45.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "strategy_family": self.strategy_family,
            "salt": self.salt,
            "max_single_step_pct_jump": self.max_single_step_pct_jump,
            "windows": [w.to_dict() for w in self.windows],
        }


@dataclass(frozen=True)
class RampScheduleDecision:
    """Result of validating and persisting a canary ramp plan."""

    experiment_id: str
    strategy_family: str
    accepted: bool
    scheduled_window_ids: tuple[str, ...]
    total_duration_seconds: int
    max_traffic_pct: float
    overlap_conflicts: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TrafficAllocation:
    """Deterministic traffic bucket assignment for an ad auction request."""

    experiment_id: str
    request_key: str
    bucket_id: int
    arm: str
    active_window_id: str | None
    traffic_pct: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FreezeRecord:
    """Audit summary returned when an experiment's canary ramp windows are frozen."""

    experiment_id: str
    frozen_count: int
    frozen_window_ids: tuple[str, ...]
    reason: str
    frozen_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
