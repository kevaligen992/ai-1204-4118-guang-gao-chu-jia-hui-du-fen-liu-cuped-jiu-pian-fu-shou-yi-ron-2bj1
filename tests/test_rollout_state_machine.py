"""Unit tests for M6 rollout_state_machine (includes TRAP-26 optimistic concurrency lock)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cuped_gatekeeper.core.ramp_wal_db import (
    GatekeeperError,
    RampWalDatabase,
    StaleRolloutVersionError,
)
from cuped_gatekeeper.rollout_state_machine.contracts import RolloutStage, TransitionCommand
from cuped_gatekeeper.rollout_state_machine.service import RolloutStateMachineService


class TestRolloutStateMachine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = RampWalDatabase(Path(self._tmp.name) / "fsm.sqlite3")
        self.svc = RolloutStateMachineService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_initialize_and_promote_ordered_canary_stages(self) -> None:
        """Ordered canary promotions increment version and update stage traffic defaults."""
        snap = self.svc.initialize_rollout("exp_fsm_01", "ocpx", initial_stage=RolloutStage.CANARY_1)
        self.assertEqual(snap.version, 1)
        self.assertEqual(snap.stage, RolloutStage.CANARY_1)

        r1 = self.svc.promote_next_stage("exp_fsm_01", expected_version=1, actor="bot", reason="step1_ok")
        self.assertEqual(r1.from_stage, RolloutStage.CANARY_1)
        self.assertEqual(r1.to_stage, RolloutStage.CANARY_5)
        self.assertEqual(r1.new_version, 2)

        r2 = self.svc.promote_next_stage("exp_fsm_01", expected_version=2, actor="bot", reason="step2_ok")
        self.assertEqual(r2.to_stage, RolloutStage.CANARY_20)
        self.assertEqual(r2.new_version, 3)
        self.assertEqual(len(self.svc.list_transitions("exp_fsm_01")), 2)

    def test_optimistic_lock_rejects_stale_version_trap_26(self) -> None:
        """TRAP-26: Concurrent worker submitting stale expected_version fails with StaleRolloutVersionError."""
        self.svc.initialize_rollout("exp_lock_01", "ocpx", initial_stage=RolloutStage.CANARY_5)
        self.svc.transition_stage(
            TransitionCommand(
                experiment_id="exp_lock_01",
                target_stage=RolloutStage.CANARY_20,
                expected_version=1,
                actor="worker_a",
                reason="healthy_lift",
            )
        )
        with self.assertRaises(StaleRolloutVersionError) as ctx:
            self.svc.transition_stage(
                TransitionCommand(
                    experiment_id="exp_lock_01",
                    target_stage=RolloutStage.ROLLED_BACK,
                    expected_version=1,
                    actor="worker_b",
                    reason="stale_rollback_attempt",
                )
            )
        self.assertEqual(ctx.exception.details["actual_version"], 2)
        current = self.svc.get_state("exp_lock_01")
        assert current is not None
        self.assertEqual(current.stage, RolloutStage.CANARY_20)
        self.assertEqual(current.version, 2)

    def test_reject_illegal_stage_skip_transition(self) -> None:
        """FSM rejects skipping directly from CANARY_1 to FULL_RELEASE."""
        self.svc.initialize_rollout("exp_skip_01", "ocpx", initial_stage=RolloutStage.CANARY_1)
        with self.assertRaises(GatekeeperError):
            self.svc.transition_stage(
                TransitionCommand(
                    experiment_id="exp_skip_01",
                    target_stage=RolloutStage.FULL_RELEASE,
                    expected_version=1,
                    actor="ops",
                    reason="unsafe_skip",
                )
            )

    def test_trigger_rollback_zeros_traffic_and_records_history(self) -> None:
        """Rollback from active canary stage forces traffic_pct to 0.0 and records audit row."""
        self.svc.initialize_rollout("exp_rb_01", "floor", initial_stage=RolloutStage.CANARY_20)
        receipt = self.svc.trigger_rollback(
            "exp_rb_01",
            expected_version=1,
            actor="breaker",
            reason="cuped_negative_lift",
        )
        self.assertEqual(receipt.to_stage, RolloutStage.ROLLED_BACK)
        self.assertEqual(receipt.traffic_pct, 0.0)
        snap = self.svc.get_state("exp_rb_01")
        assert snap is not None
        self.assertEqual(snap.stage, RolloutStage.ROLLED_BACK)
        self.assertEqual(snap.traffic_pct, 0.0)

    def test_paused_stage_can_resume_or_rollback(self) -> None:
        """PAUSED stage may legally transition back to an active canary stage or ROLLED_BACK."""
        self.svc.initialize_rollout("exp_pause_01", "ocpx", initial_stage=RolloutStage.CANARY_5)
        self.svc.transition_stage(
            TransitionCommand("exp_pause_01", RolloutStage.PAUSED, 1, "ops", "ood_investigation")
        )
        resumed = self.svc.transition_stage(
            TransitionCommand("exp_pause_01", RolloutStage.CANARY_5, 2, "ops", "resolved")
        )
        self.assertEqual(resumed.to_stage, RolloutStage.CANARY_5)
        self.assertEqual(resumed.new_version, 3)


if __name__ == "__main__":
    unittest.main()
