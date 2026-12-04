"""Data contracts for staged ad bidding canary ramp scheduling and traffic bucketing."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any


VALID_WINDOW_STATUSES: frozenset[str] = frozenset({"ACTIVE", "FROZEN", "COMPLETED", "CANCELLED"})

VALID_EPOCH_STATUSES: frozenset[str] = frozenset({"OPEN", "SEALED"})
VALID_CUTOVER_POLICIES: frozenset[str] = frozenset({"auto", "defer", "expedite"})
VALID_CUTOVER_MODES: frozenset[str] = frozenset(
    {
        "ADVANCE_UNSTARTED_WINDOW",
        "DEFER_TO_WINDOW_BOUNDARY",
        "DEFER_TO_SCHEDULED_SUCCESSOR",
        "EXPEDITE_SPLIT_OPEN_WINDOW",
    }
)

# Requests are never re-bucketed after admission: this removes the temporal-effect
# confound caused by mixing two ratios inside one analysis window and guarantees that
# requests with already-settled revenue stay in the arm that actually bid for them.
IN_FLIGHT_ASSIGNMENT_POLICY = "STICKY_ADMISSION_GROUP"
TRAFFIC_UNIT_BUCKETS = 10000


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
    epoch_id: str | None = None
    assignment_status: str = "ADMITTED"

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


@dataclass(frozen=True)
class RatioUpgradeCommand:
    """Request to raise the effective treatment ratio of an experiment's open ramp window.

    `idempotency_key` deduplicates interrupted retries and concurrent submissions: the
    same key + identical payload yields the same receipt, a different payload is rejected.
    """

    experiment_id: str
    target_traffic_pct: float
    requested_at_ts: int
    idempotency_key: str
    actor: str = "ratio_upgrade_operator"
    reason: str = "traffic_ratio_increase"
    cutover_policy: str = "auto"

    def validate(self) -> None:
        if not self.experiment_id.strip():
            raise ValueError("experiment_id must be non-empty")
        if not self.idempotency_key.strip():
            raise ValueError("idempotency_key must be non-empty")
        if not self.actor.strip() or not self.reason.strip():
            raise ValueError("actor and reason must be non-empty")
        if not (0.0 < self.target_traffic_pct <= 100.0):
            raise ValueError(f"target_traffic_pct must lie in (0, 100], got {self.target_traffic_pct}")
        if self.requested_at_ts < 0:
            raise ValueError("requested_at_ts must be non-negative")
        if self.cutover_policy not in VALID_CUTOVER_POLICIES:
            raise ValueError(f"Unsupported cutover_policy: {self.cutover_policy}")

    def payload_fingerprint(self) -> str:
        """Canonical description of the *decision-affecting* payload (not the retry timestamp)."""
        return json.dumps(
            {
                "experiment_id": self.experiment_id,
                "target_traffic_pct": self.target_traffic_pct,
                "cutover_policy": self.cutover_policy,
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RatioEpoch:
    """Immutable record of one effective ratio, active on a half-open interval [start_ts, end_ts)."""

    epoch_id: str
    experiment_id: str
    strategy_family: str
    window_id: str
    ratio_pct: float
    start_ts: int
    end_ts: int | None
    status: str
    upgrade_id: str | None
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RatioUpgradeReceipt:
    """Immutable receipt proving exactly one ratio epoch became effective for an upgrade.

    `upgrade_status` is `APPLIED` when this submission committed the epoch, and
    `REPLAYED` when the same idempotency key returned an earlier committed receipt.
    """

    upgrade_id: str
    experiment_id: str
    idempotency_key: str
    fingerprint: str
    upgrade_status: str
    cutover_mode: str
    previous_ratio_pct: float
    new_ratio_pct: float
    cutover_ts: int
    sealed_window_id: str | None
    sealed_epoch_id: str | None
    sealed_window_counts: dict[str, Any]
    successor_window_id: str | None
    successor_epoch_id: str | None
    affected_in_flight_assignments: int
    in_flight_policy: str
    requested_at_ts: int
    actor: str
    reason: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AssignmentRecord:
    """Immutable per-request grouping snapshot captured at admission time (never re-bucketed)."""

    experiment_id: str
    request_key: str
    window_id: str
    epoch_id: str
    bucket_id: int
    arm: str
    ratio_pct: float
    admitted_ts: int
    revenue_settled: bool
    revenue_amount: float
    settlement_ts: int | None
    settled_epoch_id: str | None
    settlement_count: int
    effective_end_ts: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WindowClosureAudit:
    """Read-only reconciliation proof that a closed window's grouping/counts remain untouched."""

    window_id: str
    experiment_id: str
    audit_status: str
    start_ts: int
    end_ts: int
    window_status: str
    closed_before_upgrade: bool
    authoritative_epoch_id: str | None
    authoritative_ratio_pct: float | None
    ratio_overridden_by_upgrade: bool
    assignment_counts: dict[str, int]
    assignment_total: int
    accounted_total: int
    fully_accounted: bool
    upgrade_ids_touching_window: tuple[str, ...]
    epoch_snapshot: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
