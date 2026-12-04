"""Ratio-upgrade cutover planning and closed-window reconciliation (TRAP-55 / TRAP-56).

Design rationale
----------------
A traffic-ratio increase cannot silently re-bucket requests inside an already running
analysis window: the first and second halves of that window would then contain different
arm compositions, and the lift estimate would be biased by the time effect.  Deferring
the whole upgrade until the window closes is statistically clean but postpones the
ramp target.  The planner therefore prefers an *epoch boundary inside the window*:

* the old window is **sealed at the cutover instant** (its effective interval becomes
  ``[start_ts, cutover_ts)``, its stored ratio is never rewritten),
* a **new window** ``[cutover_ts, previous_end_ts)`` carries the new ratio,
* every request keeps the epoch/arm it was admitted under (sticky assignment),
  so already-settled requests are never regrouped.

Deferral is only chosen when a successor window is already scheduled at the boundary
with a ratio that already satisfies the target (no goal delay), or when the operator
explicitly asks for ``defer``.  If the window has not started yet, the ratio is changed
in place because no request has been admitted into it.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Sequence

from cuped_gatekeeper.canary_ramp_scheduler.contracts import (
    IN_FLIGHT_ASSIGNMENT_POLICY,
    RatioEpoch,
    RampWindow,
)
from cuped_gatekeeper.core.ramp_wal_db import RatioIncreaseError, WindowStateError


@dataclass(frozen=True)
class CutoverPlan:
    """Resolved cutover decision for a ratio upgrade."""

    mode: str
    cutover_ts: int
    effective_window: RampWindow
    current_epoch: RatioEpoch | None
    successor_window: RampWindow | None
    apply_in_place: bool
    immediate_ratio_pct: float
    goal_delay_seconds: int
    rationale: str


def build_upgrade_id(experiment_id: str, idempotency_key: str) -> str:
    """Deterministic upgrade identifier: the idempotency key alone decides the effective version."""
    raw = f"{experiment_id}|{idempotency_key}"
    return "upg_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def build_epoch_id(window_id: str, upgrade_id: str | None, ratio_pct: float, start_ts: int) -> str:
    """Deterministic epoch identifier; one epoch per effective ratio interval."""
    raw = f"{window_id}|{upgrade_id or 'initial'}|{ratio_pct:.6f}|{start_ts}"
    return "epc_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def build_successor_window_id(window_id: str, upgrade_id: str) -> str:
    """Deterministic successor window identifier for an expedited split or deferred cutover."""
    return f"{window_id}~rt~{upgrade_id[-10:]}"


def find_effective_window(windows: Sequence[RampWindow], now_ts: int) -> RampWindow | None:
    """Return the ACTIVE window whose half-open interval contains ``now_ts``."""
    for win in windows:
        if win.status == "ACTIVE" and win.start_ts <= now_ts < win.end_ts:
            return win
    return None


def find_effective_epoch(epochs: Sequence[RatioEpoch], now_ts: int) -> RatioEpoch | None:
    """Return the OPEN epoch covering ``now_ts``; the latest start wins on any overlap."""
    candidates = [
        ep
        for ep in epochs
        if ep.status == "OPEN" and ep.start_ts <= now_ts and (ep.end_ts is None or now_ts < ep.end_ts)
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda ep: (ep.start_ts, ep.created_at))


def find_scheduled_successor(
    windows: Sequence[RampWindow],
    current: RampWindow,
    target_pct: float,
) -> RampWindow | None:
    """Find the ACTIVE window starting exactly at ``current.end_ts`` that already meets the target."""
    for win in windows:
        if (
            win.strategy_family == current.strategy_family
            and win.status == "ACTIVE"
            and win.window_id != current.window_id
            and win.start_ts == current.end_ts
            and win.traffic_pct >= target_pct
        ):
            return win
    return None


def plan_cutover(
    *,
    experiment_id: str,
    target_pct: float,
    requested_at_ts: int,
    cutover_policy: str,
    windows: Sequence[RampWindow],
    epochs: Sequence[RatioEpoch],
) -> CutoverPlan:
    """Decide when and how the new ratio becomes effective (idempotent, pure function)."""
    effective_window = find_effective_window(windows, requested_at_ts)
    if effective_window is None:
        upcoming = sorted(
            (
                win
                for win in windows
                if win.experiment_id == experiment_id
                and win.status == "ACTIVE"
                and win.start_ts > requested_at_ts
            ),
            key=lambda win: (win.start_ts, win.window_id),
        )
        if not upcoming:
            raise WindowStateError(
                f"No open or upcoming ACTIVE ramp window for experiment '{experiment_id}' "
                f"at requested_at_ts={requested_at_ts}",
                details={"experiment_id": experiment_id, "requested_at_ts": requested_at_ts},
            )
        nxt = upcoming[0]
        if target_pct <= nxt.traffic_pct:
            raise RatioIncreaseError(
                f"target_traffic_pct={target_pct} does not increase upcoming window ratio {nxt.traffic_pct}",
                details={
                    "window_id": nxt.window_id,
                    "current_ratio_pct": nxt.traffic_pct,
                    "target_traffic_pct": target_pct,
                },
            )
        return CutoverPlan(
            mode="ADVANCE_UNSTARTED_WINDOW",
            cutover_ts=nxt.start_ts,
            effective_window=nxt,
            current_epoch=find_effective_epoch(epochs, nxt.start_ts),
            successor_window=nxt,
            apply_in_place=True,
            immediate_ratio_pct=target_pct,
            goal_delay_seconds=0,
            rationale=(
                "no window is open yet; the upcoming window has admitted no traffic, "
                "so its ratio is raised in place before its start_ts with no regrouping risk"
            ),
        )

    current_epoch = find_effective_epoch(epochs, requested_at_ts)
    current_ratio = (
        current_epoch.ratio_pct if current_epoch is not None else effective_window.traffic_pct
    )
    if target_pct <= current_ratio:
        raise RatioIncreaseError(
            f"target_traffic_pct={target_pct} does not increase effective ratio {current_ratio}",
            details={
                "window_id": effective_window.window_id,
                "current_ratio_pct": current_ratio,
                "target_traffic_pct": target_pct,
            },
        )

    scheduled = find_scheduled_successor(windows, effective_window, target_pct)
    if cutover_policy in {"auto", "defer"} and scheduled is not None:
        return CutoverPlan(
            mode="DEFER_TO_SCHEDULED_SUCCESSOR",
            cutover_ts=effective_window.end_ts,
            effective_window=effective_window,
            current_epoch=current_epoch,
            successor_window=scheduled,
            apply_in_place=False,
            immediate_ratio_pct=scheduled.traffic_pct,
            goal_delay_seconds=0,
            rationale=(
                "an ACTIVE successor window already starts at this window's end_ts with "
                f"ratio {scheduled.traffic_pct}% >= target {target_pct}%, so closing this window "
                "here reaches the ramp goal with no delay and keeps each window statistically pure"
            ),
        )

    if cutover_policy == "defer":
        return CutoverPlan(
            mode="DEFER_TO_WINDOW_BOUNDARY",
            cutover_ts=effective_window.end_ts,
            effective_window=effective_window,
            current_epoch=current_epoch,
            successor_window=None,
            apply_in_place=False,
            immediate_ratio_pct=target_pct,
            goal_delay_seconds=max(0, effective_window.end_ts - requested_at_ts),
            rationale=(
                "operator requested deferral: the current window is closed at its natural end_ts "
                "and a successor window is created there, so the ramp goal is postponed until the "
                "boundary but no single window mixes two ratios"
            ),
        )

    cutover_ts = max(effective_window.start_ts, requested_at_ts)
    in_place = cutover_ts == effective_window.start_ts
    return CutoverPlan(
        mode="EXPEDITE_SPLIT_OPEN_WINDOW",
        cutover_ts=cutover_ts,
        effective_window=effective_window,
        current_epoch=current_epoch,
        successor_window=None,
        apply_in_place=in_place,
        immediate_ratio_pct=target_pct,
        goal_delay_seconds=0,
        rationale=(
            "waiting for the natural window end would postpone the ramp goal and no scheduled "
            "successor reaches the target, so the open window is sealed at the cutover instant "
            f"(t={cutover_ts}) and a fresh window carries {target_pct}%; each request keeps "
            "the arm it was admitted under, preventing same-window time-effect bias"
        ),
    )


def sealed_window_summary(
    assignments: Sequence[dict[str, Any]],
    *,
    window_id: str,
) -> dict[str, Any]:
    """Aggregate immutable admission/settlement counters for a window being sealed."""
    by_arm: dict[str, int] = {}
    settled_count = 0
    settled_revenue = 0.0
    in_flight_count = 0
    for row in assignments:
        if str(row["window_id"]) != window_id:
            continue
        arm = str(row["arm"])
        by_arm[arm] = by_arm.get(arm, 0) + 1
        if int(row["revenue_settled"]) != 0 or int(row["settlement_count"]) > 0:
            settled_count += 1
            settled_revenue += float(row["revenue_amount"])
        else:
            in_flight_count += 1
    total = sum(by_arm.values())
    return {
        "window_id": window_id,
        "assignment_total": total,
        "in_flight_unsettled": in_flight_count,
        "settled_count": settled_count,
        "settled_revenue": round(settled_revenue, 6),
        "by_arm": by_arm,
        "in_flight_policy": IN_FLIGHT_ASSIGNMENT_POLICY,
    }


def classify_assignment_integrity(assignments: Sequence[dict[str, Any]]) -> tuple[bool, int]:
    """Verify no admitted request was regrouped after settlement; return (sticky, violations)."""
    violations = 0
    for row in assignments:
        settled_epoch = row.get("settled_epoch_id")
        if settled_epoch is not None and str(settled_epoch) != str(row["epoch_id"]):
            violations += 1
    return violations == 0, violations
