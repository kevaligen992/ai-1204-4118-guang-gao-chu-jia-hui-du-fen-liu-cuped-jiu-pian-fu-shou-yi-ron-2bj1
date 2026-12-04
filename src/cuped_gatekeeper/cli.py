"""Command-line interface for CUPED ad-bidding canary gatekeeper workflows."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from cuped_gatekeeper.api import (
    build_service_bundle,
    parse_covariate_spec,
    parse_observation,
    parse_ramp_plan,
    route_gatekeeper_api,
)
from cuped_gatekeeper.bootstrap_ci_engine.contracts import StratifiedArmSample
from cuped_gatekeeper.core.ramp_wal_db import (
    PreperiodLeakageError,
    RampOverlapError,
    StaleRolloutVersionError,
)
from cuped_gatekeeper.covariate_preperiod_fit.contracts import PreperiodCovariateSpec
from cuped_gatekeeper.cuped_variance_reducer.contracts import CupedEvalRequest
from cuped_gatekeeper.rollout_state_machine.contracts import RolloutStage, TransitionCommand


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_json(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def run_demo_scenario(db_path: str | Path | None = None) -> dict[str, Any]:
    """Execute end-to-end positive-lift promotion and negative-lift rollback scenarios."""
    sample_dir = _repo_root() / "sample_data"
    normal_data = _load_json(sample_dir / "normal_bidding_cuped.json")
    rollback_data = _load_json(sample_dir / "negative_lift_rollback.json")

    def _execute(work_db: Path, export_dir: Path) -> dict[str, Any]:
        bundle = build_service_bundle(work_db, export_dir=export_dir)
        # 1. Schedule & evaluate positive-lift bidding strategy -> PROMOTE (CANARY_5 -> CANARY_20)
        sched_pos_code, sched_pos = route_gatekeeper_api("POST", "/api/ramp/schedule", normal_data, bundle)
        eval_pos_code, eval_pos = route_gatekeeper_api("POST", "/api/cuped/evaluate", normal_data, bundle)

        # 2. Schedule & evaluate negative-lift bidding strategy -> ROLLBACK + freeze ramps + journal
        sched_neg_code, sched_neg = route_gatekeeper_api("POST", "/api/ramp/schedule", rollback_data, bundle)
        eval_neg_code, eval_neg = route_gatekeeper_api("POST", "/api/cuped/evaluate", rollback_data, bundle)

        # 3. Verify journal hash chain and frozen windows
        _, journal_view = route_gatekeeper_api("GET", "/api/journal", None, bundle)
        _, neg_windows = route_gatekeeper_api(
            "GET",
            f"/api/ramp/schedule?experiment_id={rollback_data['experiment_id']}",
            None,
            bundle,
        )
        return {
            "mode": "demo",
            "positive_promotion": {
                "schedule_status": sched_pos_code,
                "evaluate_status": eval_pos_code,
                "action": eval_pos["breaker"]["action"],
                "variance_reduction_pct": eval_pos["cuped"]["overall_variance_reduction_pct"],
                "adjusted_relative_lift": eval_pos["cuped"]["adjusted_relative_lift"],
                "transition": {
                    "from_stage": eval_pos["propagation"]["verdict"]["from_stage"],
                    "to_stage": eval_pos["propagation"]["verdict"]["to_stage"],
                },
            },
            "negative_rollback": {
                "schedule_status": sched_neg_code,
                "evaluate_status": eval_neg_code,
                "action": eval_neg["breaker"]["action"],
                "variance_reduction_pct": eval_neg["cuped"]["overall_variance_reduction_pct"],
                "adjusted_relative_lift": eval_neg["cuped"]["adjusted_relative_lift"],
                "transition": {
                    "from_stage": eval_neg["propagation"]["verdict"]["from_stage"],
                    "to_stage": eval_neg["propagation"]["verdict"]["to_stage"],
                },
                "frozen_windows": eval_neg["propagation"]["frozen_window_ids"],
                "window_statuses": [w["status"] for w in neg_windows["windows"]],
                "rollback_command": eval_neg["propagation"]["rollback_command"],
            },
            "journal_summary": {
                "entry_count": journal_view["count"],
                "chain_valid": journal_view["integrity"]["chain_valid"],
                "head_hash": journal_view["integrity"]["head_hash"],
            },
        }

    if db_path is not None:
        base = Path(db_path)
        return _execute(base, base.parent / "demo_exports")
    with tempfile.TemporaryDirectory(prefix="cuped_demo_") as tmp_dir:
        tmp = Path(tmp_dir)
        return _execute(tmp / "demo.sqlite3", tmp / "exports")


def run_degraded_scenario(db_path: str | Path | None = None) -> dict[str, Any]:
    """Exercise all 7 degraded/edge-case TRAPs safely and emit structured diagnostics JSON."""
    fixture = _load_json(_repo_root() / "sample_data" / "degraded_bidding_fixture.json")

    def _execute(work_db: Path, export_dir: Path) -> dict[str, Any]:
        bundle = build_service_bundle(work_db, export_dir=export_dir)
        deg_start = int(fixture["experiment_start_ts"])

        # TRAP-25: Overlapping effective ramp windows rejected
        overlap_blocked = False
        overlap_conflicts = 0
        try:
            plan = parse_ramp_plan(
                {
                    "experiment_id": fixture["experiment_id"],
                    "strategy_family": fixture["strategy_family"],
                    "windows": fixture["overlapping_ramp_windows"],
                }
            )
            bundle.ramp_scheduler.schedule_plan(plan)
        except RampOverlapError as exc:
            overlap_blocked = True
            overlap_conflicts = int(exc.details.get("conflict_count", 0))

        # TRAP-32: Welford stability on large-offset (1e9 + delta) and constant covariates
        offset_obs = tuple(parse_observation(r) for r in fixture["large_offset_preperiod"])
        const_obs = tuple(parse_observation(r) for r in fixture["constant_covariate_preperiod"])
        spec_raw = PreperiodCovariateSpec(
            covariate_name="lifetime_spend_offset",
            covariate_version="v1.0",
            experiment_start_ts=deg_start,
            transform_mode="raw",
            min_preperiod_samples=10,
        )
        offset_theta = bundle.preperiod_fit.fit_theta(offset_obs, spec_raw)
        const_theta = bundle.preperiod_fit.fit_theta(const_obs, spec_raw)

        # TRAP-42: Treatment-period leakage strictly rejected during theta fitting
        leaked_row = parse_observation(fixture["leaked_treatment_row"])
        leakage_blocked = False
        try:
            bundle.preperiod_fit.fit_theta((*offset_obs, leaked_row), spec_raw, strict_isolation=True)
        except PreperiodLeakageError:
            leakage_blocked = True

        # TRAP-43: Empty treatment arm handled without crash in bootstrap CI
        empty_arm_samples = [
            StratifiedArmSample(stratum=s["stratum"], arm=s["arm"], value=float(s["value"]))
            for s in fixture["empty_treatment_arm_samples"]
        ]
        empty_arm_ci = bundle.bootstrap_ci.evaluate_samples(empty_arm_samples)

        # TRAP-44 + TRAP-54: OOD spend outlier quarantined & covariate spec change invalidates CUPED cache
        ood_exp = fixture["ood_spike_experiment"]
        ood_pre = tuple(parse_observation(r) for r in ood_exp["preperiod_observations"])
        ood_rows = tuple(parse_observation(r) for r in ood_exp["experiment_observations"])
        spec_v1 = parse_covariate_spec(ood_exp["covariate_spec"])
        spec_v2 = PreperiodCovariateSpec(
            covariate_name=spec_v1.covariate_name,
            covariate_version="v2.2_log",
            experiment_start_ts=spec_v1.experiment_start_ts,
            transform_mode="log1p",
            min_preperiod_samples=spec_v1.min_preperiod_samples,
        )
        res_v1 = bundle.cuped_reducer.evaluate(
            CupedEvalRequest(
                experiment_id=ood_exp["experiment_id"],
                covariate_spec=spec_v1,
                preperiod_observations=ood_pre,
                experiment_observations=ood_rows,
            )
        )
        res_v2 = bundle.cuped_reducer.evaluate(
            CupedEvalRequest(
                experiment_id=ood_exp["experiment_id"],
                covariate_spec=spec_v2,
                preperiod_observations=ood_pre,
                experiment_observations=ood_rows,
            )
        )
        ood_decision, _ = bundle.negative_breaker.evaluate(res_v1)

        # TRAP-26: Optimistic concurrency lock rejects stale rollout transition
        bundle.state_machine.initialize_rollout(
            fixture["experiment_id"],
            fixture["strategy_family"],
            initial_stage=RolloutStage.CANARY_1,
        )
        bundle.state_machine.transition_stage(
            TransitionCommand(
                experiment_id=fixture["experiment_id"],
                target_stage=RolloutStage.CANARY_5,
                expected_version=1,
                actor="degraded_probe",
                reason="advance_to_v2",
            )
        )
        stale_lock_rejected = False
        try:
            bundle.state_machine.transition_stage(
                TransitionCommand(
                    experiment_id=fixture["experiment_id"],
                    target_stage=RolloutStage.CANARY_20,
                    expected_version=1,
                    actor="stale_worker",
                    reason="stale_version_attempt",
                )
            )
        except StaleRolloutVersionError:
            stale_lock_rejected = True

        return {
            "mode": "degraded",
            "checks": {
                "overlap_window_rejected": overlap_blocked,
                "overlap_conflict_count": overlap_conflicts,
                "large_offset_theta": round(offset_theta.theta, 4),
                "constant_covariate_theta": const_theta.theta,
                "constant_covariate_reason": const_theta.degenerate_reason,
                "preperiod_leakage_rejected": leakage_blocked,
                "empty_arm_ci_status": empty_arm_ci.status,
                "empty_arm_ci_valid": empty_arm_ci.is_valid,
                "ood_quarantined_count": ood_decision.outlier_audit.quarantined_count,
                "ood_calibrated_action": ood_decision.action,
                "cache_invalidated_on_spec_change": len(res_v2.invalidated_previous_keys) > 0,
                "stale_rollout_version_rejected": stale_lock_rejected,
            },
        }

    if db_path is not None:
        base = Path(db_path)
        return _execute(base, base.parent / "degraded_exports")
    with tempfile.TemporaryDirectory(prefix="cuped_degraded_") as tmp_dir:
        tmp = Path(tmp_dir)
        return _execute(tmp / "degraded.sqlite3", tmp / "exports")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cuped-gatekeeper", description="Ad bidding CUPED canary gatekeeper CLI")
    parser.add_argument("--db", default=None, help="Optional SQLite WAL path (temp DB used for demo/degraded if omitted)")
    parser.add_argument("--config", default=None, help="Optional path to cuped_gates.json")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run normal promotion and negative-lift rollback demonstration")
    sub.add_parser("degraded", help="Run degraded/dirty boundary validation scenarios")

    p_sched = sub.add_parser("schedule", help="Register canary ramp windows from JSON payload file")
    p_sched.add_argument("--input", required=True, help="Path to ramp schedule JSON file")

    p_eval = sub.add_parser("evaluate", help="Evaluate CUPED lift, bootstrap CI, breaker, and propagate verdict")
    p_eval.add_argument("--input", required=True, help="Path to experiment evaluation JSON file")

    p_trans = sub.add_parser("transition", help="Execute an optimistic-locked rollout stage transition")
    p_trans.add_argument("--experiment-id", required=True)
    p_trans.add_argument("--target-stage", required=True, choices=[s.value for s in RolloutStage])
    p_trans.add_argument("--expected-version", required=True, type=int)
    p_trans.add_argument("--actor", default="cli_operator")
    p_trans.add_argument("--reason", default="cli_transition")

    p_jour = sub.add_parser("journal", help="Inspect hash-chained gatekeeper verdict journal")
    p_jour.add_argument("--experiment-id", default=None)
    p_jour.add_argument("--action", default=None)
    p_jour.add_argument("--limit", type=int, default=50)

    p_up = sub.add_parser("ratio-upgrade", help="Raise a ramp ratio with an idempotent cutover receipt")
    p_up.add_argument("--experiment-id", required=True)
    p_up.add_argument("--target-pct", required=True, type=float)
    p_up.add_argument("--requested-at-ts", required=True, type=int)
    p_up.add_argument("--idempotency-key", required=True)
    p_up.add_argument("--cutover-policy", default="auto", choices=["auto", "defer", "expedite"])
    p_up.add_argument("--actor", default="cli_ratio_upgrade")
    p_up.add_argument("--reason", default="traffic_ratio_increase")

    p_settle = sub.add_parser("settle", help="Settle revenue for an admitted request without regrouping")
    p_settle.add_argument("--experiment-id", required=True)
    p_settle.add_argument("--request-key", required=True)
    p_settle.add_argument("--revenue-amount", required=True, type=float)
    p_settle.add_argument("--settled-ts", required=True, type=int)

    p_waudit = sub.add_parser("window-audit", help="Reconcile a closed window's immutable grouping and counts")
    p_waudit.add_argument("--window-id", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        report = run_demo_scenario(db_path=args.db)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    if args.command == "degraded":
        report = run_degraded_scenario(db_path=args.db)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    db_file = Path(args.db) if args.db else Path(tempfile.gettempdir()) / "cuped_gatekeeper_cli.sqlite3"
    bundle = build_service_bundle(db_file, config_path=args.config)

    if args.command == "schedule":
        payload = _load_json(args.input)
        status, body = route_gatekeeper_api("POST", "/api/ramp/schedule", payload, bundle)
    elif args.command == "evaluate":
        payload = _load_json(args.input)
        status, body = route_gatekeeper_api("POST", "/api/cuped/evaluate", payload, bundle)
    elif args.command == "transition":
        payload = {
            "experiment_id": args.experiment_id,
            "target_stage": args.target_stage,
            "expected_version": args.expected_version,
            "actor": args.actor,
            "reason": args.reason,
        }
        status, body = route_gatekeeper_api("POST", "/api/ramp/transition", payload, bundle)
    elif args.command == "journal":
        qs_parts: list[str] = [f"limit={args.limit}"]
        if args.experiment_id:
            qs_parts.append(f"experiment_id={args.experiment_id}")
        if args.action:
            qs_parts.append(f"action={args.action}")
        status, body = route_gatekeeper_api("GET", "/api/journal?" + "&".join(qs_parts), None, bundle)
    elif args.command == "ratio-upgrade":
        payload = {
            "experiment_id": args.experiment_id,
            "target_traffic_pct": args.target_pct,
            "requested_at_ts": args.requested_at_ts,
            "idempotency_key": args.idempotency_key,
            "cutover_policy": args.cutover_policy,
            "actor": args.actor,
            "reason": args.reason,
        }
        status, body = route_gatekeeper_api("POST", "/api/ramp/ratio-upgrade", payload, bundle)
    elif args.command == "settle":
        payload = {
            "experiment_id": args.experiment_id,
            "request_key": args.request_key,
            "revenue_amount": args.revenue_amount,
            "settled_ts": args.settled_ts,
        }
        status, body = route_gatekeeper_api("POST", "/api/ramp/settle", payload, bundle)
    elif args.command == "window-audit":
        status, body = route_gatekeeper_api(
            "GET", f"/api/ramp/window-audit?window_id={args.window_id}", None, bundle
        )
    else:
        parser.error(f"Unknown command: {args.command}")
        return 2

    print(json.dumps({"status": status, "result": body}, indent=2, ensure_ascii=False))
    return 0 if int(status) < 400 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
