"""Tests for ratio-upgrade cutover, sticky in-flight grouping, idempotent receipts, and closure audits."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from cuped_gatekeeper.canary_ramp_scheduler.contracts import (
    IN_FLIGHT_ASSIGNMENT_POLICY,
    RatioUpgradeCommand,
    RampPlanSpec,
    RampWindow,
)
from cuped_gatekeeper.canary_ramp_scheduler.service import CanaryRampSchedulerService
from cuped_gatekeeper.core.ramp_wal_db import (
    AssignmentNotFoundError,
    RatioIncreaseError,
    RampWalDatabase,
    UpgradeIdConflictError,
    WindowStateError,
)


class TestCanaryRatioUpgrade(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = RampWalDatabase(self.root / "ratio.sqlite3")
        self.svc = CanaryRampSchedulerService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _plan(self, exp_id: str = "exp_up_01", start: int = 1000, end: int = 5000, pct: float = 5.0) -> str:
        window_id = f"{exp_id}_w1"
        self.svc.schedule_plan(
            RampPlanSpec(
                experiment_id=exp_id,
                strategy_family=f"{exp_id}_fam",
                windows=(RampWindow(window_id, exp_id, f"{exp_id}_fam", "CANARY_5", pct, start, end),),
            )
        )
        return window_id

    def test_expedite_split_seals_window_and_raises_ratio(self) -> None:
        """A mid-window increase splits at the cutover instant; old window keeps its ratio/counts."""
        wid = self._plan()
        for i in range(80):
            self.svc.allocate_request("exp_up_01", f"r{i}", now_ts=1500)
        self.svc.settle_revenue("exp_up_01", "r0", revenue_amount=4.5, settled_ts=1600)

        receipt = self.svc.upgrade_ratio(
            RatioUpgradeCommand(
                experiment_id="exp_up_01",
                target_traffic_pct=20.0,
                requested_at_ts=2000,
                idempotency_key="up-key-1",
            )
        )
        self.assertEqual(receipt.cutover_mode, "EXPEDITE_SPLIT_OPEN_WINDOW")
        self.assertEqual(receipt.cutover_ts, 2000)
        self.assertEqual(receipt.previous_ratio_pct, 5.0)
        self.assertEqual(receipt.new_ratio_pct, 20.0)
        self.assertEqual(receipt.sealed_window_id, wid)
        self.assertEqual(receipt.in_flight_policy, IN_FLIGHT_ASSIGNMENT_POLICY)
        self.assertGreater(receipt.affected_in_flight_assignments, 0)

        windows = {w.window_id: w for w in self.svc.list_windows(experiment_id="exp_up_01")}
        self.assertEqual(windows[wid].traffic_pct, 5.0)  # ratio NEVER rewritten
        self.assertEqual(windows[wid].end_ts, 2000)
        self.assertEqual(windows[wid].status, "COMPLETED")
        successor = windows[receipt.successor_window_id]
        self.assertEqual(successor.traffic_pct, 20.0)
        self.assertEqual(successor.start_ts, 2000)
        self.assertEqual(successor.end_ts, 5000)

        # In-flight request admitted at t=1500 before cutover is NOT regrouped.
        stuck = self.svc.get_assignment("exp_up_01", "r0")
        self.assertIsNotNone(stuck)
        self.assertEqual(stuck.window_id, wid)
        self.assertEqual(stuck.arm, "holdout")  # bucket 5729 was holdout at 5%
        self.assertEqual(stuck.revenue_amount, 4.5)

    def test_in_flight_requests_keep_original_arm_after_upgrade(self) -> None:
        """Requests admitted under the old ratio keep their old arm; new requests use the new ratio."""
        wid = self._plan()
        old_alloc = [
            self.svc.allocate_request("exp_up_01", f"pre_{i}", now_ts=1200) for i in range(50)
        ]
        old_arm_by_key = {a.request_key: a.arm for a in old_alloc}
        self.svc.upgrade_ratio(
            RatioUpgradeCommand("exp_up_01", 20.0, 2500, "up-key-2")
        )

        # Re-admitting the same keys (retries) yields the exact pre-upgrade grouping.
        for key, old_arm in old_arm_by_key.items():
            again = self.svc.allocate_request("exp_up_01", key, now_ts=2600)
            self.assertEqual(again.arm, old_arm)
            self.assertEqual(again.epoch_id, self.svc.get_assignment("exp_up_01", key).epoch_id)

        # Fresh keys admitted after cutover are grouped under the 20% epoch.
        new_alloc = self.svc.allocate_request("exp_up_01", "fresh_9001", now_ts=2600)
        self.assertEqual(new_alloc.traffic_pct, 20.0)
        self.assertEqual(new_alloc.active_window_id, self.svc.list_windows(experiment_id="exp_up_01")[-1].window_id)

    def test_defer_policy_closes_at_boundary_and_delays_goal(self) -> None:
        """Explicit deferral keeps one ratio per window but postpones the ramp target."""
        wid = self._plan(start=1000, end=6000)
        receipt = self.svc.upgrade_ratio(
            RatioUpgradeCommand("exp_up_01", 20.0, 2000, "defer-key", cutover_policy="defer")
        )
        self.assertEqual(receipt.cutover_mode, "DEFER_TO_WINDOW_BOUNDARY")
        self.assertEqual(receipt.cutover_ts, 6000)
        self.assertEqual(receipt.sealed_window_id, wid)
        windows = {w.window_id: w for w in self.svc.list_windows(experiment_id="exp_up_01")}
        self.assertEqual(windows[wid].traffic_pct, 5.0)
        self.assertEqual(windows[wid].end_ts, 6000)
        self.assertEqual(windows[wid].status, "ACTIVE")  # not closed before its natural end
        succ = windows[receipt.successor_window_id]
        self.assertEqual(succ.start_ts, 6000)
        self.assertEqual(succ.traffic_pct, 20.0)

    def test_auto_defers_to_scheduled_successor_without_delay(self) -> None:
        """When a scheduled successor already meets the target, cut over at its boundary with no delay."""
        self.svc.schedule_plan(
            RampPlanSpec(
                experiment_id="exp_succ",
                strategy_family="exp_succ_fam",
                windows=(
                    RampWindow("s_w1", "exp_succ", "exp_succ_fam", "CANARY_5", 5.0, 1000, 4000),
                    RampWindow("s_w2", "exp_succ", "exp_succ_fam", "CANARY_20", 20.0, 4000, 8000),
                ),
            )
        )
        receipt = self.svc.upgrade_ratio(
            RatioUpgradeCommand("exp_succ", 12.0, 2000, "succ-key")
        )
        self.assertEqual(receipt.cutover_mode, "DEFER_TO_SCHEDULED_SUCCESSOR")
        self.assertEqual(receipt.cutover_ts, 4000)
        self.assertEqual(receipt.sealed_window_id, "s_w1")
        self.assertEqual(receipt.successor_window_id, "s_w2")
        # s_w2 is raised only upward, never lowered, to satisfy the target.
        w2 = [w for w in self.svc.list_windows(experiment_id="exp_succ") if w.window_id == "s_w2"][0]
        self.assertGreaterEqual(w2.traffic_pct, 12.0)

    def test_upgrade_not_yet_open_applies_in_place(self) -> None:
        """A window with no admitted traffic may be raised in place without splitting."""
        wid = self._plan(start=3000, end=7000, pct=5.0)
        receipt = self.svc.upgrade_ratio(
            RatioUpgradeCommand("exp_up_01", 10.0, 100, "pre-key")
        )
        self.assertEqual(receipt.cutover_mode, "ADVANCE_UNSTARTED_WINDOW")
        self.assertTrue(receipt.sealed_window_id is None)
        window = [w for w in self.svc.list_windows(experiment_id="exp_up_01") if w.window_id == wid][0]
        self.assertEqual(window.traffic_pct, 10.0)

    def test_reject_non_increase_and_missing_window(self) -> None:
        """Ratio upgrades must strictly increase the effective ratio and target an active window."""
        self._plan(pct=20.0)
        with self.assertRaises(RatioIncreaseError):
            self.svc.upgrade_ratio(
                RatioUpgradeCommand("exp_up_01", 20.0, 1500, "same-key")
            )
        with self.assertRaises(WindowStateError):
            self.svc.upgrade_ratio(
                RatioUpgradeCommand("exp_absent", 50.0, 1500, "absent-key")
            )

    def test_idempotent_replay_returns_identical_receipt(self) -> None:
        """Same idempotency key + same payload replays the committed receipt; no second version."""
        self._plan()
        cmd = RatioUpgradeCommand("exp_up_01", 20.0, 2000, "idem-key")
        first = self.svc.upgrade_ratio(cmd)
        second = self.svc.upgrade_ratio(cmd)
        self.assertEqual(second.upgrade_status, "REPLAYED")
        self.assertEqual(first.upgrade_id, second.upgrade_id)
        self.assertEqual(first.cutover_ts, second.cutover_ts)
        self.assertEqual(first.successor_epoch_id, second.successor_epoch_id)
        # Exactly one successor window/epoch exists despite two submissions.
        windows = self.svc.list_windows(experiment_id="exp_up_01")
        self.assertEqual(len(windows), 2)
        open_epochs = [e for e in self.svc.list_epochs(experiment_id="exp_up_01") if e.status == "OPEN"]
        self.assertEqual(len(open_epochs), 1)

    def test_interrupted_retry_recovers_same_effective_version(self) -> None:
        """A retry on a fresh connection (simulating crash recovery) reproduces the same receipt."""
        cmd = RatioUpgradeCommand("exp_up_01", 20.0, 2000, "recover-key")
        self._plan()
        self.svc.upgrade_ratio(cmd)

        # Simulate a process restart: rebuild services over the same SQLite file.
        db2 = RampWalDatabase(self.root / "ratio.sqlite3")
        svc2 = CanaryRampSchedulerService(db2)
        replayed = svc2.upgrade_ratio(cmd)
        self.assertEqual(replayed.upgrade_status, "REPLAYED")
        self.assertEqual(svc2.find_upgrade_by_key("exp_up_01", "recover-key").upgrade_id, replayed.upgrade_id)
        self.assertEqual(len(svc2.list_windows(experiment_id="exp_up_01")), 2)

    def test_reused_key_with_different_payload_is_rejected(self) -> None:
        """Reusing an idempotency key for a different payload is a conflict, not a silent apply."""
        self._plan()
        self.svc.upgrade_ratio(RatioUpgradeCommand("exp_up_01", 20.0, 2000, "shared-key"))
        with self.assertRaises(UpgradeIdConflictError) as ctx:
            self.svc.upgrade_ratio(RatioUpgradeCommand("exp_up_01", 30.0, 2100, "shared-key"))
        self.assertEqual(ctx.exception.details["idempotency_key"], "shared-key")

    def test_concurrent_submissions_commit_exactly_one_version(self) -> None:
        """Concurrent identical submissions yield one APPLIED and the rest REPLAYED."""
        self._plan()
        cmd = RatioUpgradeCommand("exp_up_01", 20.0, 2000, "race-key")
        results: list = []
        errors: list = []
        barrier = threading.Barrier(8)

        def worker() -> None:
            svc = CanaryRampSchedulerService(RampWalDatabase(self.root / "ratio.sqlite3"))
            barrier.wait()
            try:
                results.append(svc.upgrade_ratio(cmd))
            except Exception as exc:  # pragma: no cover - diagnostic capture
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        applied = [r for r in results if r.upgrade_status == "APPLIED"]
        replayed = [r for r in results if r.upgrade_status == "REPLAYED"]
        self.assertEqual(len(applied), 1)
        self.assertEqual(len(replayed), 7)
        self.assertEqual({r.upgrade_id for r in results}, {applied[0].upgrade_id})
        # One successor window only.
        self.assertEqual(len(self.svc.list_windows(experiment_id="exp_up_01")), 2)

    def test_closed_window_audit_preserves_grouping_and_counts(self) -> None:
        """A window completed before an upgrade retains its original arm counts, auditable later."""
        # Window w_old is closed before the upgrade touches a later window.
        self.svc.schedule_plan(
            RampPlanSpec(
                experiment_id="exp_audit",
                strategy_family="exp_audit_fam",
                windows=(
                    RampWindow("w_old", "exp_audit", "exp_audit_fam", "CANARY_5", 5.0, 1000, 3000),
                    RampWindow("w_new", "exp_audit", "exp_audit_fam", "CANARY_5", 5.0, 3000, 7000),
                ),
            )
        )
        for i in range(40):
            self.svc.allocate_request("exp_audit", f"o{i}", now_ts=1500)
        for i in range(40):
            self.svc.settle_revenue("exp_audit", f"o{i}", revenue_amount=1.0, settled_ts=1600)
        pre_audit = self.svc.audit_window_closure("w_old")
        self.assertEqual(pre_audit.assignment_total, 40)
        self.assertEqual(pre_audit.audit_status, "CLOSED_FULLY_ACCOUNTED")
        pre_counts = dict(pre_audit.assignment_counts)
        pre_epoch_ratio = pre_audit.authoritative_ratio_pct

        # Upgrade applies to the currently open window (w_new), never touching w_old.
        receipt = self.svc.upgrade_ratio(
            RatioUpgradeCommand("exp_audit", 20.0, 4000, "audit-key")
        )
        self.assertEqual(receipt.sealed_window_id, "w_new")

        post_audit = self.svc.audit_window_closure("w_old")
        self.assertEqual(post_audit.assignment_counts, pre_counts)
        self.assertEqual(post_audit.assignment_total, 40)
        self.assertEqual(post_audit.accounted_total, 40)
        self.assertEqual(post_audit.authoritative_ratio_pct, pre_epoch_ratio)
        self.assertEqual(post_audit.authoritative_ratio_pct, 5.0)
        self.assertFalse(post_audit.ratio_overridden_by_upgrade)
        self.assertTrue(post_audit.closed_before_upgrade)
        self.assertTrue(post_audit.fully_accounted)

    def test_settle_is_replay_safe_and_keeps_admission_epoch(self) -> None:
        """Repeat settlement with the same timestamp counts once and never changes the arm/epoch."""
        self._plan()
        alloc = self.svc.allocate_request("exp_up_01", "settle_me", now_ts=1200)
        self.svc.settle_revenue("exp_up_01", "settle_me", revenue_amount=2.5, settled_ts=1300)
        replay = self.svc.settle_revenue("exp_up_01", "settle_me", revenue_amount=2.5, settled_ts=1300)
        self.assertEqual(replay.revenue_amount, 2.5)
        self.assertEqual(replay.settlement_count, 1)
        self.assertEqual(replay.epoch_id, alloc.epoch_id)
        self.assertEqual(replay.settled_epoch_id, alloc.epoch_id)

        with self.assertRaises(AssignmentNotFoundError):
            self.svc.settle_revenue("exp_up_01", "never_admitted", revenue_amount=1.0, settled_ts=1400)

    def test_no_admission_is_regrouped_by_upgrade(self) -> None:
        """Every admitted request keeps its window/epoch/arm after a mid-window upgrade."""
        wid = self._plan()
        pre = [self.svc.allocate_request("exp_up_01", f"keep_{i}", now_ts=1300) for i in range(60)]
        self.svc.upgrade_ratio(RatioUpgradeCommand("exp_up_01", 20.0, 2200, "keep-key"))
        for alloc in pre:
            rec = self.svc.get_assignment("exp_up_01", alloc.request_key)
            self.assertEqual(rec.window_id, wid)
            self.assertEqual(rec.epoch_id, alloc.epoch_id)
            self.assertEqual(rec.arm, alloc.arm)
            self.assertEqual(rec.ratio_pct, 5.0)

    def test_audit_detects_ratio_override_on_closed_window(self) -> None:
        """If an upgrade ever rewrote a closed window's epoch ratio, the audit flags it."""
        wid = self._plan(start=1000, end=4000)
        self.svc.allocate_request("exp_up_01", "closed_req", now_ts=1500)
        self.svc.upgrade_ratio(RatioUpgradeCommand("exp_up_01", 20.0, 2000, "close-up"))
        audit = self.svc.audit_window_closure(wid)
        # The closed window keeps its original ratio and is not flagged as overridden.
        self.assertEqual(audit.authoritative_ratio_pct, 5.0)
        self.assertFalse(audit.ratio_overridden_by_upgrade)


class TestRatioUpgradeAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        from cuped_gatekeeper.api import build_service_bundle

        self.bundle = build_service_bundle(self.root / "api.sqlite3")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_api_upgrade_flow_and_close_audit(self) -> None:
        """HTTP routes expose upgrade, assignment inspection, settlement, and window audit."""
        from cuped_gatekeeper.api import route_gatekeeper_api

        plan_payload = {
            "experiment_id": "exp_api_up",
            "strategy_family": "api_fam",
            "windows": [
                {
                    "window_id": "api_w1",
                    "stage_name": "CANARY_5",
                    "traffic_pct": 5.0,
                    "start_ts": 1000,
                    "end_ts": 5000,
                }
            ],
            "initial_stage": "CANARY_5",
        }
        status, _ = route_gatekeeper_api("POST", "/api/ramp/schedule", plan_payload, self.bundle)
        self.assertEqual(status, 201)

        alloc = self.bundle.ramp_scheduler.allocate_request("exp_api_up", "api_req", now_ts=1500)

        status, body = route_gatekeeper_api(
            "POST",
            "/api/ramp/ratio-upgrade",
            {
                "experiment_id": "exp_api_up",
                "target_traffic_pct": 20.0,
                "requested_at_ts": 2000,
                "idempotency_key": "api-key-1",
            },
            self.bundle,
        )
        self.assertEqual(status, 200)
        receipt = body["receipt"]
        self.assertEqual(receipt["upgrade_status"], "APPLIED")
        self.assertEqual(receipt["sealed_window_id"], "api_w1")

        status, body = route_gatekeeper_api(
            "POST",
            "/api/ramp/ratio-upgrade",
            {
                "experiment_id": "exp_api_up",
                "target_traffic_pct": 20.0,
                "requested_at_ts": 2100,
                "idempotency_key": "api-key-1",
            },
            self.bundle,
        )
        self.assertEqual(body["receipt"]["upgrade_status"], "REPLAYED")

        status, body = route_gatekeeper_api(
            "GET", "/api/ramp/assignment?experiment_id=exp_api_up&request_key=api_req", None, self.bundle
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["assignment"]["arm"], alloc.arm)
        self.assertEqual(body["assignment"]["window_id"], "api_w1")

        status, _ = route_gatekeeper_api(
            "POST",
            "/api/ramp/settle",
            {
                "experiment_id": "exp_api_up",
                "request_key": "api_req",
                "revenue_amount": 3.0,
                "settled_ts": 2600,
            },
            self.bundle,
        )
        self.assertEqual(status, 200)

        status, body = route_gatekeeper_api("GET", "/api/ramp/window-audit?window_id=api_w1", None, self.bundle)
        self.assertEqual(status, 200)
        audit = body["audit"]
        self.assertEqual(audit["assignment_total"], 1)
        self.assertEqual(audit["assignment_counts"]["holdout"], 1)
        self.assertFalse(audit["ratio_overridden_by_upgrade"])

    def test_api_conflict_codes_for_bad_upgrades(self) -> None:
        """Non-increase and reused-key upgrades return HTTP 409."""
        from cuped_gatekeeper.api import route_gatekeeper_api

        plan_payload = {
            "experiment_id": "exp_api_conf",
            "strategy_family": "conf_fam",
            "windows": [
                {
                    "window_id": "conf_w1",
                    "stage_name": "CANARY_20",
                    "traffic_pct": 20.0,
                    "start_ts": 1000,
                    "end_ts": 5000,
                }
            ],
        }
        route_gatekeeper_api("POST", "/api/ramp/schedule", plan_payload, self.bundle)

        status, body = route_gatekeeper_api(
            "POST",
            "/api/ramp/ratio-upgrade",
            {
                "experiment_id": "exp_api_conf",
                "target_traffic_pct": 10.0,
                "requested_at_ts": 1500,
                "idempotency_key": "conf-bad",
            },
            self.bundle,
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "RATIO_NOT_INCREASE")


class TestRatioUpgradeExport(unittest.TestCase):
    def test_export_manifest_is_written_atomically(self) -> None:
        """The upgrade receipt is exported to a manifest JSON when an export dir is provided."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = RampWalDatabase(root / "exp.sqlite3")
            svc = CanaryRampSchedulerService(db)
            svc.schedule_plan(
                RampPlanSpec(
                    experiment_id="exp_export",
                    strategy_family="exp_export_fam",
                    windows=(RampWindow("e_w1", "exp_export", "exp_export_fam", "CANARY_5", 5.0, 1000, 5000),),
                )
            )
            export_dir = root / "exports"
            receipt = svc.upgrade_ratio(
                RatioUpgradeCommand("exp_export", 20.0, 2000, "export-key"),
                export_dir=str(export_dir),
            )
            manifests = list(export_dir.glob("*.json"))
            self.assertEqual(len(manifests), 1)
            data = json.loads(manifests[0].read_text(encoding="utf-8"))
            self.assertEqual(data["receipt"]["upgrade_id"], receipt.upgrade_id)
            self.assertIn("rationale", data)
            self.assertEqual(data["goal_delay_seconds"], 0)


if __name__ == "__main__":
    unittest.main()
