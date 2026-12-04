"""Interval overlap detection (TRAP-25), ramp progression guards, and salted traffic bucketing."""

from __future__ import annotations

import hashlib
from typing import Any, Sequence

from cuped_gatekeeper.canary_ramp_scheduler.contracts import RampWindow, TrafficAllocation
from cuped_gatekeeper.core.ramp_wal_db import RampOverlapError


def windows_overlap(left: RampWindow, right: RampWindow) -> bool:
    """Return True when two half-open effective windows [start_ts, end_ts) intersect."""
    return left.start_ts < right.end_ts and right.start_ts < left.end_ts


def find_effective_window_overlaps(
    candidate_windows: Sequence[RampWindow],
    existing_windows: Sequence[RampWindow],
) -> list[dict[str, Any]]:
    """Detect effective-window overlaps within candidate batch and against active stored windows (TRAP-25).

    Uses sweep-line ordering by (strategy_family, start_ts, end_ts) on half-open intervals
    [start_ts, end_ts). Adjacent boundaries where prev.end_ts == next.start_ts are valid
    and do not overlap.
    """
    conflicts: list[dict[str, Any]] = []
    active_existing = [w for w in existing_windows if w.status == "ACTIVE"]

    # Check intra-batch overlaps within the same strategy family via sorted sweep-line.
    by_family: dict[str, list[RampWindow]] = {}
    for win in candidate_windows:
        by_family.setdefault(win.strategy_family, []).append(win)

    for family, family_wins in by_family.items():
        ordered = sorted(family_wins, key=lambda item: (item.start_ts, item.end_ts, item.window_id))
        for idx in range(len(ordered) - 1):
            curr = ordered[idx]
            nxt = ordered[idx + 1]
            if windows_overlap(curr, nxt):
                conflicts.append(
                    {
                        "scope": "intra_plan",
                        "strategy_family": family,
                        "left_window_id": curr.window_id,
                        "right_window_id": nxt.window_id,
                        "overlap_start": max(curr.start_ts, nxt.start_ts),
                        "overlap_end": min(curr.end_ts, nxt.end_ts),
                    }
                )

    # Check candidate windows against persisted ACTIVE windows in the same strategy family.
    for cand in candidate_windows:
        for stored in active_existing:
            if stored.strategy_family != cand.strategy_family:
                continue
            if stored.window_id == cand.window_id:
                conflicts.append(
                    {
                        "scope": "duplicate_window_id",
                        "strategy_family": cand.strategy_family,
                        "left_window_id": stored.window_id,
                        "right_window_id": cand.window_id,
                        "overlap_start": cand.start_ts,
                        "overlap_end": cand.end_ts,
                    }
                )
                continue
            if windows_overlap(cand, stored):
                conflicts.append(
                    {
                        "scope": "persisted_conflict",
                        "strategy_family": cand.strategy_family,
                        "left_window_id": stored.window_id,
                        "left_experiment_id": stored.experiment_id,
                        "right_window_id": cand.window_id,
                        "right_experiment_id": cand.experiment_id,
                        "overlap_start": max(cand.start_ts, stored.start_ts),
                        "overlap_end": min(cand.end_ts, stored.end_ts),
                    }
                )
    return conflicts


def validate_ramp_progression(
    candidate_windows: Sequence[RampWindow],
    max_single_step_pct_jump: float,
) -> None:
    """Validate individual window bounds and monotonic ramp percentage progression."""
    if not candidate_windows:
        raise ValueError("Ramp plan must contain at least one effective window")
    for win in candidate_windows:
        win.validate()

    ordered = sorted(candidate_windows, key=lambda item: (item.start_ts, item.end_ts))
    prev_pct: float | None = None
    for win in ordered:
        if prev_pct is not None:
            if win.traffic_pct < prev_pct:
                raise ValueError(
                    f"Ramp traffic_pct regressed from {prev_pct}% to {win.traffic_pct}% at {win.window_id}"
                )
            jump = win.traffic_pct - prev_pct
            if jump > max_single_step_pct_jump:
                raise ValueError(
                    f"Ramp step jump {jump:.2f}% exceeds safety cap {max_single_step_pct_jump:.2f}% at {win.window_id}"
                )
        prev_pct = win.traffic_pct


def assert_no_window_overlap(
    candidate_windows: Sequence[RampWindow],
    existing_windows: Sequence[RampWindow],
) -> None:
    """Raise RampOverlapError with structured conflict diagnostics if any window overlaps."""
    conflicts = find_effective_window_overlaps(candidate_windows, existing_windows)
    if conflicts:
        first = conflicts[0]
        raise RampOverlapError(
            f"Effective ramp window overlap detected between {first['left_window_id']} and {first['right_window_id']}",
            details={"conflict_count": len(conflicts), "conflicts": conflicts},
        )


def compute_bucket_id(request_key: str, experiment_id: str, salt: str, total_buckets: int = 10000) -> int:
    """Deterministically hash an ad request key into [0, total_buckets) using SHA-256."""
    if total_buckets <= 0:
        raise ValueError("total_buckets must be positive")
    digest = hashlib.sha256(f"{salt}|{experiment_id}|{request_key}".encode("utf-8")).digest()
    raw_int = int.from_bytes(digest[:8], byteorder="big", signed=False)
    return raw_int % total_buckets


def resolve_arm_for_bucket(bucket_id: int, traffic_pct: float, total_buckets: int = 10000) -> str:
    """Map a fixed admission bucket to treatment/control/holdout for one effective ratio.

    The bucket is computed once from the request key; only the ratio cutoffs depend on
    the effective epoch, so two requests admitted under different ratios may map to
    different arms while each keeps its own immutable admission grouping.
    """
    treatment_cutoff = int(round((traffic_pct / 100.0) * total_buckets))
    control_cutoff = min(total_buckets, treatment_cutoff * 2)
    if bucket_id < treatment_cutoff:
        return "treatment"
    if bucket_id < control_cutoff:
        return "control"
    return "holdout"


def assign_traffic_arm(
    request_key: str,
    experiment_id: str,
    now_ts: int,
    windows: Sequence[RampWindow],
    salt: str = "bid_gatekeeper_salt_4118",
) -> TrafficAllocation:
    """Assign an auction request to treatment/control/holdout based on active effective window."""
    active_window: RampWindow | None = None
    for win in windows:
        if win.experiment_id == experiment_id and win.status == "ACTIVE" and win.start_ts <= now_ts < win.end_ts:
            active_window = win
            break

    bucket_id = compute_bucket_id(request_key, experiment_id, salt, total_buckets=10000)
    if active_window is None:
        return TrafficAllocation(
            experiment_id=experiment_id,
            request_key=request_key,
            bucket_id=bucket_id,
            arm="control",
            active_window_id=None,
            traffic_pct=0.0,
        )

    arm = resolve_arm_for_bucket(bucket_id, active_window.traffic_pct, total_buckets=10000)
    return TrafficAllocation(
        experiment_id=experiment_id,
        request_key=request_key,
        bucket_id=bucket_id,
        arm=arm,
        active_window_id=active_window.window_id,
        traffic_pct=active_window.traffic_pct,
    )
