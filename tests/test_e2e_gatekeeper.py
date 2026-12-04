"""End-to-end integration tests for CLI commands, pure HTTP API router, and WAL propagation."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from http import HTTPStatus
from pathlib import Path

from cuped_gatekeeper.api import build_service_bundle, route_gatekeeper_api
from cuped_gatekeeper.cli import main as cli_main


class TestE2EGatekeeper(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.sample_dir = Path(__file__).resolve().parents[1] / "sample_data"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_demo_executes_promotion_and_negative_lift_rollback(self) -> None:
        """CLI demo exits 0 and returns valid JSON covering promotion, rollback, freeze, and journal."""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["demo"])
        self.assertEqual(code, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report["mode"], "demo")
        self.assertEqual(report["positive_promotion"]["action"], "PROMOTE")
        self.assertEqual(report["positive_promotion"]["transition"]["to_stage"], "CANARY_20")
        self.assertEqual(report["negative_rollback"]["action"], "ROLLBACK")
        self.assertEqual(report["negative_rollback"]["transition"]["to_stage"], "ROLLED_BACK")
        self.assertTrue(all(st == "FROZEN" for st in report["negative_rollback"]["window_statuses"]))
        self.assertTrue(report["journal_summary"]["chain_valid"])

    def test_cli_degraded_exercises_all_traps_cleanly(self) -> None:
        """CLI degraded exits 0 and verifies safe handling of all 7 TRAP boundary conditions."""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["degraded"])
        self.assertEqual(code, 0)
        report = json.loads(buf.getvalue())
        checks = report["checks"]
        self.assertTrue(checks["overlap_window_rejected"])
        self.assertAlmostEqual(checks["large_offset_theta"], 0.75, places=1)
        self.assertEqual(checks["constant_covariate_theta"], 0.0)
        self.assertTrue(checks["preperiod_leakage_rejected"])
        self.assertEqual(checks["empty_arm_ci_status"], "DEGRADED_EMPTY_ARM")
        self.assertEqual(checks["ood_quarantined_count"], 1)
        self.assertEqual(checks["ood_calibrated_action"], "PROMOTE")
        self.assertTrue(checks["cache_invalidated_on_spec_change"])
        self.assertTrue(checks["stale_rollout_version_rejected"])

    def test_api_health_routes_and_full_rollback_lifecycle(self) -> None:
        """Pure route_gatekeeper_api handles /healthz, /routes, schedule, evaluate, transition, journal."""
        bundle = build_service_bundle(
            self.tmp_root / "api_e2e.sqlite3",
            export_dir=self.tmp_root / "exports",
        )
        status_h, health = route_gatekeeper_api("GET", "/healthz", None, bundle)
        self.assertEqual(status_h, HTTPStatus.OK)
        self.assertEqual(health["journal_mode"], "wal")

        status_r, routes = route_gatekeeper_api("GET", "/routes", None, bundle)
        self.assertEqual(status_r, HTTPStatus.OK)
        self.assertGreaterEqual(len(routes["routes"]), 6)

        rollback_fixture = json.loads((self.sample_dir / "negative_lift_rollback.json").read_text(encoding="utf-8"))
        st_sched, sched_resp = route_gatekeeper_api("POST", "/api/ramp/schedule", rollback_fixture, bundle)
        self.assertEqual(st_sched, HTTPStatus.CREATED)
        self.assertTrue(sched_resp["schedule"]["accepted"])

        st_eval, eval_resp = route_gatekeeper_api("POST", "/api/cuped/evaluate", rollback_fixture, bundle)
        self.assertEqual(st_eval, HTTPStatus.OK)
        self.assertEqual(eval_resp["breaker"]["action"], "ROLLBACK")
        self.assertEqual(eval_resp["propagation"]["verdict"]["to_stage"], "ROLLED_BACK")

        exp_id = rollback_fixture["experiment_id"]
        st_state, state_resp = route_gatekeeper_api("GET", f"/api/ramp/transition?experiment_id={exp_id}", None, bundle)
        self.assertEqual(st_state, HTTPStatus.OK)
        self.assertEqual(state_resp["state"]["stage"], "ROLLED_BACK")
        self.assertEqual(state_resp["state"]["version"], 2)

        st_j, journal_resp = route_gatekeeper_api("GET", f"/api/journal?experiment_id={exp_id}", None, bundle)
        self.assertEqual(st_j, HTTPStatus.OK)
        self.assertEqual(journal_resp["count"], 1)
        self.assertTrue(journal_resp["integrity"]["chain_valid"])

    def test_api_conflict_responses_for_overlap_and_stale_version(self) -> None:
        """API returns HTTP 409 Conflict for overlapping windows and stale transition versions."""
        bundle = build_service_bundle(self.tmp_root / "conflicts.sqlite3")
        normal_fixture = json.loads((self.sample_dir / "normal_bidding_cuped.json").read_text(encoding="utf-8"))
        st1, _ = route_gatekeeper_api("POST", "/api/ramp/schedule", normal_fixture, bundle)
        self.assertEqual(st1, HTTPStatus.CREATED)

        st_dup, dup_body = route_gatekeeper_api("POST", "/api/ramp/schedule", normal_fixture, bundle)
        self.assertEqual(st_dup, HTTPStatus.CONFLICT)
        self.assertEqual(dup_body["error"], "RAMP_WINDOW_OVERLAP")

        exp_id = normal_fixture["experiment_id"]
        st_tr1, _ = route_gatekeeper_api(
            "POST",
            "/api/ramp/transition",
            {
                "experiment_id": exp_id,
                "target_stage": "CANARY_20",
                "expected_version": 1,
                "actor": "ops",
                "reason": "step_up",
            },
            bundle,
        )
        self.assertEqual(st_tr1, HTTPStatus.OK)

        st_stale, stale_body = route_gatekeeper_api(
            "POST",
            "/api/ramp/transition",
            {
                "experiment_id": exp_id,
                "target_stage": "CANARY_50",
                "expected_version": 1,
                "actor": "stale_ops",
                "reason": "stale_step",
            },
            bundle,
        )
        self.assertEqual(st_stale, HTTPStatus.CONFLICT)
        self.assertEqual(stale_body["error"], "STALE_ROLLOUT_VERSION")

    def test_cli_schedule_evaluate_transition_and_journal_subcommands(self) -> None:
        """CLI subcommands schedule -> evaluate -> transition -> journal share SQLite WAL state."""
        db_file = self.tmp_root / "cli_flow.sqlite3"
        normal_path = str(self.sample_dir / "normal_bidding_cuped.json")
        for cmd in (
            ["--db", str(db_file), "schedule", "--input", normal_path],
            ["--db", str(db_file), "evaluate", "--input", normal_path],
            [
                "--db",
                str(db_file),
                "transition",
                "--experiment-id",
                "exp_bid_ocpx_001",
                "--target-stage",
                "CANARY_50",
                "--expected-version",
                "2",
                "--reason",
                "post_eval_ramp",
            ],
            ["--db", str(db_file), "journal", "--experiment-id", "exp_bid_ocpx_001"],
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(cmd)
            self.assertEqual(rc, 0, msg=f"CLI command failed: {cmd} -> {buf.getvalue()}")
            parsed = json.loads(buf.getvalue())
            self.assertLess(parsed["status"], 400)


if __name__ == "__main__":
    unittest.main()
