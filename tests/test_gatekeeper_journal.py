"""Unit tests for M7 gatekeeper_journal cross-module propagation and hash-chain verification."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from cuped_gatekeeper.canary_ramp_scheduler.contracts import RampPlanSpec, RampWindow
from cuped_gatekeeper.canary_ramp_scheduler.service import CanaryRampSchedulerService
from cuped_gatekeeper.core.ramp_wal_db import RampWalDatabase
from cuped_gatekeeper.gatekeeper_journal.contracts import JournalQueryFilter
from cuped_gatekeeper.gatekeeper_journal.service import GatekeeperJournalService
from cuped_gatekeeper.negative_lift_breaker.contracts import BreakerDecision, OutlierAuditReport
from cuped_gatekeeper.rollout_state_machine.contracts import RolloutStage
from cuped_gatekeeper.rollout_state_machine.service import RolloutStateMachineService


class TestGatekeeperJournal(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.db = RampWalDatabase(root / "journal.sqlite3")
        self.scheduler = CanaryRampSchedulerService(self.db)
        self.fsm = RolloutStateMachineService(self.db)
        self.export_dir = root / "manifests"
        self.journal = GatekeeperJournalService(
            db=self.db,
            ramp_scheduler=self.scheduler,
            state_machine=self.fsm,
            export_dir=self.export_dir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _dummy_audit(self, quarantined: int = 0) -> OutlierAuditReport:
        return OutlierAuditReport(
            total_observations=48,
            quarantined_count=quarantined,
            quarantined_ratio=quarantined / 48.0,
            quarantined_entity_ids=("e_bad",) if quarantined else (),
            spend_median=120.0,
            spend_mad=12.0,
            spend_upper_fence=500.0,
            excessive_corruption=False,
        )

    def test_rollback_verdict_propagates_across_fsm_scheduler_and_journal(self) -> None:
        """ROLLBACK verdict transitions FSM, freezes active ramp windows, writes WAL & JSON manifest."""
        plan = RampPlanSpec(
            experiment_id="exp_prop_01",
            strategy_family="reserve_floor",
            windows=(
                RampWindow("wp1", "exp_prop_01", "reserve_floor", "CANARY_5", 5.0, 1000, 4000),
                RampWindow("wp2", "exp_prop_01", "reserve_floor", "CANARY_20", 20.0, 4000, 8000),
            ),
        )
        self.scheduler.schedule_plan(plan)
        self.fsm.initialize_rollout("exp_prop_01", "reserve_floor", initial_stage=RolloutStage.CANARY_5)

        decision = BreakerDecision(
            experiment_id="exp_prop_01",
            action="ROLLBACK",
            severity="CRITICAL",
            calibrated_relative_lift=-0.082,
            calibrated_z_score=-4.2,
            ci_lower_relative=-0.11,
            ci_upper_relative=-0.055,
            should_rollback=True,
            should_freeze_ramps=True,
            outlier_audit=self._dummy_audit(),
            guardrails=(),
            reasons=("Severe negative CUPED lift",),
        )
        outcome = self.journal.apply_verdict(decision, strategy_family="reserve_floor")

        self.assertTrue(outcome.state_transitioned)
        self.assertTrue(outcome.ramps_frozen)
        self.assertEqual(outcome.frozen_window_ids, ("wp1", "wp2"))
        self.assertIsNotNone(outcome.rollback_command)
        assert outcome.manifest_path is not None
        self.assertTrue(Path(outcome.manifest_path).is_file())
        manifest_data = json.loads(Path(outcome.manifest_path).read_text(encoding="utf-8"))
        self.assertEqual(manifest_data["verdict"]["to_stage"], "ROLLED_BACK")

        state = self.fsm.get_state("exp_prop_01")
        assert state is not None
        self.assertEqual(state.stage, RolloutStage.ROLLED_BACK)
        self.assertEqual(self.scheduler.list_windows(experiment_id="exp_prop_01", active_only=True), [])

    def test_promote_verdict_advances_stage_without_freezing_ramps(self) -> None:
        """PROMOTE verdict promotes CANARY_5 to CANARY_20 while keeping ramp windows active."""
        self.scheduler.schedule_plan(
            RampPlanSpec(
                experiment_id="exp_prom_01",
                strategy_family="ocpx",
                windows=(RampWindow("w_p1", "exp_prom_01", "ocpx", "CANARY_5", 5.0, 1000, 5000),),
            )
        )
        self.fsm.initialize_rollout("exp_prom_01", "ocpx", initial_stage=RolloutStage.CANARY_5)
        decision = BreakerDecision(
            experiment_id="exp_prom_01",
            action="PROMOTE",
            severity="INFO",
            calibrated_relative_lift=0.048,
            calibrated_z_score=3.5,
            ci_lower_relative=0.021,
            ci_upper_relative=0.074,
            should_rollback=False,
            should_freeze_ramps=False,
            outlier_audit=self._dummy_audit(),
            guardrails=(),
            reasons=("Positive CUPED lift",),
        )
        outcome = self.journal.apply_verdict(decision, strategy_family="ocpx")
        self.assertTrue(outcome.state_transitioned)
        self.assertFalse(outcome.ramps_frozen)
        self.assertEqual(outcome.verdict.to_stage, "CANARY_20")
        self.assertIsNone(outcome.rollback_command)
        self.assertEqual(len(self.scheduler.list_windows(experiment_id="exp_prom_01", active_only=True)), 1)

    def test_quarantine_ood_verdict_pauses_fsm_and_freezes_ramps(self) -> None:
        """QUARANTINE_OOD verdict moves rollout to PAUSED and freezes scheduled windows."""
        self.scheduler.schedule_plan(
            RampPlanSpec(
                experiment_id="exp_ood_01",
                strategy_family="pacing",
                windows=(RampWindow("w_o1", "exp_ood_01", "pacing", "CANARY_5", 5.0, 1000, 5000),),
            )
        )
        self.fsm.initialize_rollout("exp_ood_01", "pacing", initial_stage=RolloutStage.CANARY_5)
        decision = BreakerDecision(
            experiment_id="exp_ood_01",
            action="QUARANTINE_OOD",
            severity="CRITICAL",
            calibrated_relative_lift=0.01,
            calibrated_z_score=0.4,
            ci_lower_relative=-0.02,
            ci_upper_relative=0.04,
            should_rollback=False,
            should_freeze_ramps=True,
            outlier_audit=self._dummy_audit(quarantined=10),
            guardrails=(),
            reasons=("OOD corruption exceeded threshold",),
        )
        outcome = self.journal.apply_verdict(decision, strategy_family="pacing")
        self.assertEqual(outcome.verdict.to_stage, "PAUSED")
        self.assertTrue(outcome.ramps_frozen)

    def test_hash_chain_integrity_detects_tampering(self) -> None:
        """Tampering with a persisted SQLite journal row breaks verify_integrity()."""
        for idx, action in enumerate(("HOLD", "PROMOTE")):
            dec = BreakerDecision(
                experiment_id=f"exp_chain_{idx}",
                action=action,
                severity="INFO",
                calibrated_relative_lift=0.02,
                calibrated_z_score=2.1,
                ci_lower_relative=0.005,
                ci_upper_relative=0.035,
                should_rollback=False,
                should_freeze_ramps=False,
                outlier_audit=self._dummy_audit(),
                guardrails=(),
                reasons=("chain_test",),
            )
            self.journal.apply_verdict(dec, strategy_family="ocpx")

        ok_check = self.journal.verify_integrity()
        self.assertTrue(ok_check.chain_valid)
        self.assertEqual(ok_check.total_entries, 2)

        with self.db.transaction() as conn:
            conn.execute("UPDATE gatekeeper_journal SET adjusted_lift = 0.999 WHERE seq_id = 1")

        broken_check = self.journal.verify_integrity()
        self.assertFalse(broken_check.chain_valid)
        self.assertEqual(len(broken_check.broken_verdict_ids), 1)

    def test_query_journal_filters_by_experiment_and_action(self) -> None:
        """Journal query filters accurately by experiment_id and action."""
        for exp_id, action in (("exp_q1", "PROMOTE"), ("exp_q2", "HOLD"), ("exp_q1", "HOLD")):
            dec = BreakerDecision(
                experiment_id=exp_id,
                action=action,
                severity="INFO",
                calibrated_relative_lift=0.03,
                calibrated_z_score=2.2,
                ci_lower_relative=0.01,
                ci_upper_relative=0.05,
                should_rollback=False,
                should_freeze_ramps=False,
                outlier_audit=self._dummy_audit(),
                guardrails=(),
                reasons=("filter_test",),
            )
            self.journal.apply_verdict(dec, strategy_family="ocpx", auto_promote=False)

        q1 = self.journal.query_journal(JournalQueryFilter(experiment_id="exp_q1"))
        self.assertEqual(len(q1), 2)
        holds = self.journal.query_journal(JournalQueryFilter(action="HOLD"))
        self.assertEqual(len(holds), 2)


if __name__ == "__main__":
    unittest.main()
