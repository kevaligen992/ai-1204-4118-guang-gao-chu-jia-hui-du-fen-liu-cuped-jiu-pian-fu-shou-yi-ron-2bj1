"""Service facade propagating breaker verdicts across FSM, ramp scheduler, and SQLite WAL journal."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from cuped_gatekeeper.canary_ramp_scheduler.service import CanaryRampSchedulerService
from cuped_gatekeeper.core.ramp_wal_db import RampWalDatabase, atomic_write_json, utc_now_iso
from cuped_gatekeeper.gatekeeper_journal.contracts import (
    AuditChainVerification,
    GatekeeperVerdictRecord,
    JournalQueryFilter,
    PropagationOutcome,
)
from cuped_gatekeeper.gatekeeper_journal.verdict_audit_ledger import (
    GENESIS_HASH,
    build_rollback_directive,
    build_verdict_id,
    compute_verdict_hash,
    row_to_verdict_record,
    verify_verdict_chain,
)
from cuped_gatekeeper.negative_lift_breaker.contracts import BreakerDecision
from cuped_gatekeeper.rollout_state_machine.contracts import RolloutStage, TransitionCommand
from cuped_gatekeeper.rollout_state_machine.service import RolloutStateMachineService


class GatekeeperJournalService:
    """Coordinates cross-module verdict propagation and tamper-evident SQLite WAL journaling."""

    def __init__(
        self,
        db: RampWalDatabase,
        ramp_scheduler: CanaryRampSchedulerService,
        state_machine: RolloutStateMachineService,
        export_dir: str | Path | None = None,
    ) -> None:
        self.db = db
        self.ramp_scheduler = ramp_scheduler
        self.state_machine = state_machine
        self.export_dir = Path(export_dir) if export_dir is not None else None

    def apply_verdict(
        self,
        decision: BreakerDecision,
        *,
        strategy_family: str,
        actor: str = "cuped_gatekeeper_engine",
        auto_promote: bool = True,
        expected_version: int | None = None,
    ) -> PropagationOutcome:
        """Propagate breaker verdict to rollout FSM, ramp scheduler, SQLite WAL journal, and JSON manifest."""
        state = self.state_machine.get_state(decision.experiment_id)
        if state is None:
            state = self.state_machine.initialize_rollout(
                decision.experiment_id,
                strategy_family,
                initial_stage=RolloutStage.CANARY_5,
                actor=actor,
            )

        version_to_use = expected_version if expected_version is not None else state.version
        from_stage = state.stage.value
        to_stage = from_stage
        new_version = state.version
        state_transitioned = False
        ramps_frozen = False
        frozen_window_ids: tuple[str, ...] = ()
        reason_summary = "; ".join(decision.reasons) or f"breaker_action={decision.action}"

        if decision.should_rollback:
            if state.stage != RolloutStage.ROLLED_BACK:
                receipt = self.state_machine.trigger_rollback(
                    decision.experiment_id,
                    expected_version=version_to_use,
                    actor=actor,
                    reason=reason_summary,
                )
                to_stage = receipt.to_stage.value
                new_version = receipt.new_version
                state_transitioned = True
            freeze_rec = self.ramp_scheduler.freeze_experiment_ramps(
                decision.experiment_id,
                reason=f"AUTO_ROLLBACK: {reason_summary}",
            )
            frozen_window_ids = freeze_rec.frozen_window_ids
            ramps_frozen = freeze_rec.frozen_count > 0
        elif decision.action == "QUARANTINE_OOD":
            if state.stage not in {RolloutStage.PAUSED, RolloutStage.ROLLED_BACK}:
                receipt = self.state_machine.transition_stage(
                    TransitionCommand(
                        experiment_id=decision.experiment_id,
                        target_stage=RolloutStage.PAUSED,
                        expected_version=version_to_use,
                        actor=actor,
                        reason=reason_summary,
                        traffic_pct_override=0.0,
                    )
                )
                to_stage = receipt.to_stage.value
                new_version = receipt.new_version
                state_transitioned = True
            freeze_rec = self.ramp_scheduler.freeze_experiment_ramps(
                decision.experiment_id,
                reason=f"OOD_QUARANTINE: {reason_summary}",
            )
            frozen_window_ids = freeze_rec.frozen_window_ids
            ramps_frozen = freeze_rec.frozen_count > 0
        elif decision.action == "PROMOTE" and auto_promote:
            if state.stage not in {RolloutStage.FULL_RELEASE, RolloutStage.PAUSED, RolloutStage.ROLLED_BACK}:
                receipt = self.state_machine.promote_next_stage(
                    decision.experiment_id,
                    expected_version=version_to_use,
                    actor=actor,
                    reason=reason_summary,
                )
                to_stage = receipt.to_stage.value
                new_version = receipt.new_version
                state_transitioned = True

        created_at = utc_now_iso()
        rollback_cmd = build_rollback_directive(
            decision,
            strategy_family=strategy_family,
            from_stage=from_stage,
            to_stage=to_stage,
            rollout_version=new_version,
            frozen_window_ids=frozen_window_ids,
            issued_at=created_at,
        )

        with self.db.transaction() as conn:
            last_row = conn.execute(
                "SELECT entry_hash FROM gatekeeper_journal ORDER BY seq_id DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(last_row["entry_hash"]) if last_row is not None else GENESIS_HASH
            verdict_id = build_verdict_id(
                decision.experiment_id,
                decision.action,
                new_version,
                prev_hash,
                created_at,
            )
            entry_hash = compute_verdict_hash(
                prev_hash,
                verdict_id=verdict_id,
                experiment_id=decision.experiment_id,
                strategy_family=strategy_family,
                action=decision.action,
                from_stage=from_stage,
                to_stage=to_stage,
                rollout_version=new_version,
                frozen_windows=len(frozen_window_ids),
                adjusted_lift=decision.calibrated_relative_lift,
                ci_lower=decision.ci_lower_relative,
                ci_upper=decision.ci_upper_relative,
                ood_quarantined=decision.outlier_audit.quarantined_count,
                created_at=created_at,
            )
            payload_doc = {
                "reasons": list(decision.reasons),
                "severity": decision.severity,
                "frozen_window_ids": list(frozen_window_ids),
                "rollback_command": rollback_cmd,
            }
            conn.execute(
                """
                INSERT INTO gatekeeper_journal (
                    verdict_id, experiment_id, strategy_family, action,
                    from_stage, to_stage, rollout_version, frozen_windows,
                    adjusted_lift, ci_lower, ci_upper, ood_quarantined,
                    prev_hash, entry_hash, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    verdict_id,
                    decision.experiment_id,
                    strategy_family,
                    decision.action,
                    from_stage,
                    to_stage,
                    new_version,
                    len(frozen_window_ids),
                    decision.calibrated_relative_lift,
                    decision.ci_lower_relative,
                    decision.ci_upper_relative,
                    decision.outlier_audit.quarantined_count,
                    prev_hash,
                    entry_hash,
                    json.dumps(payload_doc, sort_keys=True, ensure_ascii=False),
                    created_at,
                ),
            )

        verdict_record = GatekeeperVerdictRecord(
            verdict_id=verdict_id,
            experiment_id=decision.experiment_id,
            strategy_family=strategy_family,
            action=decision.action,
            from_stage=from_stage,
            to_stage=to_stage,
            rollout_version=new_version,
            frozen_windows=len(frozen_window_ids),
            adjusted_lift=decision.calibrated_relative_lift,
            ci_lower=decision.ci_lower_relative,
            ci_upper=decision.ci_upper_relative,
            ood_quarantined=decision.outlier_audit.quarantined_count,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            created_at=created_at,
            reasons=decision.reasons,
        )

        manifest_path_str: str | None = None
        if self.export_dir is not None:
            manifest_file = atomic_write_json(
                self.export_dir / f"{decision.experiment_id}_{verdict_id}.json",
                {
                    "verdict": verdict_record.to_dict(),
                    "rollback_command": rollback_cmd,
                    "decision": decision.to_dict(),
                },
            )
            manifest_path_str = str(manifest_file)

        return PropagationOutcome(
            verdict=verdict_record,
            state_transitioned=state_transitioned,
            ramps_frozen=ramps_frozen,
            frozen_window_ids=frozen_window_ids,
            manifest_path=manifest_path_str,
            rollback_command=rollback_cmd,
        )

    def query_journal(self, query: JournalQueryFilter | None = None) -> list[GatekeeperVerdictRecord]:
        """List persisted verdicts filtered by experiment_id and/or action."""
        flt = query or JournalQueryFilter()
        clauses: list[str] = []
        params: list[Any] = []
        if flt.experiment_id is not None:
            clauses.append("experiment_id = ?")
            params.append(flt.experiment_id)
        if flt.action is not None:
            clauses.append("action = ?")
            params.append(flt.action)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(500, flt.limit)))
        rows = self.db.fetch_all(
            f"SELECT * FROM gatekeeper_journal {where_sql} ORDER BY seq_id ASC LIMIT ?",
            tuple(params),
        )
        return [row_to_verdict_record(row) for row in rows]

    def verify_integrity(self) -> AuditChainVerification:
        """Audit the entire SQLite WAL verdict journal hash chain for tamper detection."""
        rows = self.db.fetch_all("SELECT * FROM gatekeeper_journal ORDER BY seq_id ASC")
        records = [row_to_verdict_record(row) for row in rows]
        return verify_verdict_chain(records)
