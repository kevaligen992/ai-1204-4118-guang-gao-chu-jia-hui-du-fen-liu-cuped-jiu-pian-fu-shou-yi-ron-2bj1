"""Hash-chained verdict ledger cryptography, rollback directive builder, and chain verifier."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Sequence

from cuped_gatekeeper.gatekeeper_journal.contracts import (
    AuditChainVerification,
    GatekeeperVerdictRecord,
)
from cuped_gatekeeper.negative_lift_breaker.contracts import BreakerDecision


GENESIS_HASH = "0" * 64


def compute_verdict_hash(
    prev_hash: str,
    *,
    verdict_id: str,
    experiment_id: str,
    strategy_family: str,
    action: str,
    from_stage: str,
    to_stage: str,
    rollout_version: int,
    frozen_windows: int,
    adjusted_lift: float,
    ci_lower: float | None,
    ci_upper: float | None,
    ood_quarantined: int,
    created_at: str,
) -> str:
    """Compute canonical SHA-256 chain link digest binding this verdict to prev_hash."""
    canonical = {
        "prev_hash": prev_hash,
        "verdict_id": verdict_id,
        "experiment_id": experiment_id,
        "strategy_family": strategy_family,
        "action": action,
        "from_stage": from_stage,
        "to_stage": to_stage,
        "rollout_version": rollout_version,
        "frozen_windows": frozen_windows,
        "adjusted_lift": round(adjusted_lift, 6),
        "ci_lower": None if ci_lower is None else round(ci_lower, 6),
        "ci_upper": None if ci_upper is None else round(ci_upper, 6),
        "ood_quarantined": ood_quarantined,
        "created_at": created_at,
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_verdict_id(experiment_id: str, action: str, rollout_version: int, prev_hash: str, created_at: str) -> str:
    """Derive a deterministic unique verdict identifier."""
    raw = f"{experiment_id}|{action}|v{rollout_version}|{prev_hash[:16]}|{created_at}"
    return "vrd_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def build_rollback_directive(
    decision: BreakerDecision,
    *,
    strategy_family: str,
    from_stage: str,
    to_stage: str,
    rollout_version: int,
    frozen_window_ids: Sequence[str],
    issued_at: str,
) -> dict[str, Any] | None:
    """Assemble structured automated rollback command payload when breaker demands rollback/freeze."""
    if not decision.should_rollback and not decision.should_freeze_ramps:
        return None
    return {
        "directive_type": "AUTO_ROLLBACK" if decision.should_rollback else "FREEZE_RAMP_OOD",
        "experiment_id": decision.experiment_id,
        "strategy_family": strategy_family,
        "target_stage": to_stage,
        "previous_stage": from_stage,
        "target_traffic_pct": 0.0,
        "rollout_version": rollout_version,
        "frozen_window_ids": list(frozen_window_ids),
        "severity": decision.severity,
        "calibrated_relative_lift": round(decision.calibrated_relative_lift, 6),
        "calibrated_z_score": round(decision.calibrated_z_score, 6),
        "reasons": list(decision.reasons),
        "issued_at": issued_at,
    }


def verify_verdict_chain(records: Sequence[GatekeeperVerdictRecord]) -> AuditChainVerification:
    """Verify hash-chain continuity across ordered persisted GatekeeperVerdictRecord entries."""
    if not records:
        return AuditChainVerification(
            total_entries=0,
            chain_valid=True,
            broken_verdict_ids=(),
            head_hash=GENESIS_HASH,
        )

    expected_prev = GENESIS_HASH
    broken: list[str] = []
    for rec in records:
        recomputed = compute_verdict_hash(
            rec.prev_hash,
            verdict_id=rec.verdict_id,
            experiment_id=rec.experiment_id,
            strategy_family=rec.strategy_family,
            action=rec.action,
            from_stage=rec.from_stage,
            to_stage=rec.to_stage,
            rollout_version=rec.rollout_version,
            frozen_windows=rec.frozen_windows,
            adjusted_lift=rec.adjusted_lift,
            ci_lower=rec.ci_lower,
            ci_upper=rec.ci_upper,
            ood_quarantined=rec.ood_quarantined,
            created_at=rec.created_at,
        )
        if rec.prev_hash != expected_prev or rec.entry_hash != recomputed:
            broken.append(rec.verdict_id)
        expected_prev = rec.entry_hash

    return AuditChainVerification(
        total_entries=len(records),
        chain_valid=len(broken) == 0,
        broken_verdict_ids=tuple(broken),
        head_hash=records[-1].entry_hash,
    )


def row_to_verdict_record(row: dict[str, Any]) -> GatekeeperVerdictRecord:
    """Deserialize a SQLite gatekeeper_journal row into a GatekeeperVerdictRecord."""
    payload = json.loads(str(row["payload_json"])) if row.get("payload_json") else {}
    reasons = tuple(str(r) for r in payload.get("reasons", []))
    return GatekeeperVerdictRecord(
        verdict_id=str(row["verdict_id"]),
        experiment_id=str(row["experiment_id"]),
        strategy_family=str(row["strategy_family"]),
        action=str(row["action"]),
        from_stage=str(row["from_stage"]),
        to_stage=str(row["to_stage"]),
        rollout_version=int(row["rollout_version"]),
        frozen_windows=int(row["frozen_windows"]),
        adjusted_lift=float(row["adjusted_lift"]),
        ci_lower=None if row["ci_lower"] is None else float(row["ci_lower"]),
        ci_upper=None if row["ci_upper"] is None else float(row["ci_upper"]),
        ood_quarantined=int(row["ood_quarantined"]),
        prev_hash=str(row["prev_hash"]),
        entry_hash=str(row["entry_hash"]),
        created_at=str(row["created_at"]),
        reasons=reasons,
    )
