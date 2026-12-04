"""Pure stdlib HTTP API router and ThreadingHTTPServer gateway for CUPED bidding gatekeeper."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from cuped_gatekeeper.bootstrap_ci_engine.contracts import BootstrapConfig
from cuped_gatekeeper.bootstrap_ci_engine.service import BootstrapCIEngineService
from cuped_gatekeeper.canary_ramp_scheduler.contracts import (
    RatioUpgradeCommand,
    RampPlanSpec,
    RampWindow,
)
from cuped_gatekeeper.canary_ramp_scheduler.service import CanaryRampSchedulerService
from cuped_gatekeeper.core.ramp_wal_db import (
    GatekeeperError,
    RampWalDatabase,
    load_gate_config,
)
from cuped_gatekeeper.covariate_preperiod_fit.contracts import (
    AuctionObservation,
    PreperiodCovariateSpec,
)
from cuped_gatekeeper.covariate_preperiod_fit.service import CovariatePreperiodFitService
from cuped_gatekeeper.cuped_variance_reducer.contracts import CupedEvalRequest
from cuped_gatekeeper.cuped_variance_reducer.service import CupedVarianceReducerService
from cuped_gatekeeper.gatekeeper_journal.contracts import JournalQueryFilter
from cuped_gatekeeper.gatekeeper_journal.service import GatekeeperJournalService
from cuped_gatekeeper.negative_lift_breaker.contracts import BreakerPolicy
from cuped_gatekeeper.negative_lift_breaker.service import NegativeLiftBreakerService
from cuped_gatekeeper.rollout_state_machine.contracts import RolloutStage, TransitionCommand
from cuped_gatekeeper.rollout_state_machine.service import RolloutStateMachineService


API_ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "SQLite WAL health and config readiness check"},
    {"method": "GET", "path": "/routes", "summary": "List available CUPED gatekeeper API endpoints"},
    {"method": "GET", "path": "/api/ramp/schedule", "summary": "List scheduled canary ramp windows"},
    {"method": "POST", "path": "/api/ramp/schedule", "summary": "Register staged canary ramp plan with overlap guard"},
    {"method": "POST", "path": "/api/cuped/evaluate", "summary": "Run CUPED + bootstrap CI + breaker + propagation"},
    {"method": "GET", "path": "/api/ramp/transition", "summary": "Read rollout stage snapshot and history"},
    {"method": "POST", "path": "/api/ramp/transition", "summary": "Execute optimistic-locked rollout transition"},
    {"method": "POST", "path": "/api/ramp/ratio-upgrade", "summary": "Raise a ramp ratio with idempotent cutover and sticky in-flight grouping"},
    {"method": "POST", "path": "/api/ramp/settle", "summary": "Settle request revenue without regrouping the admission"},
    {"method": "GET", "path": "/api/ramp/assignment", "summary": "Inspect the sticky admission grouping for a request key"},
    {"method": "GET", "path": "/api/ramp/window-audit", "summary": "Reconcile a closed window's immutable grouping and counts"},
    {"method": "GET", "path": "/api/journal", "summary": "Query hash-chained gatekeeper verdict journal"},
)


@dataclass
class GatekeeperServiceBundle:
    """Wired service graph backed by a shared SQLite WAL database and policy config."""

    db: RampWalDatabase
    config: dict[str, Any]
    ramp_scheduler: CanaryRampSchedulerService
    preperiod_fit: CovariatePreperiodFitService
    cuped_reducer: CupedVarianceReducerService
    bootstrap_ci: BootstrapCIEngineService
    negative_breaker: NegativeLiftBreakerService
    state_machine: RolloutStateMachineService
    journal: GatekeeperJournalService


def build_service_bundle(
    db_path: str | Path,
    *,
    config_path: str | Path | None = None,
    export_dir: str | Path | None = None,
) -> GatekeeperServiceBundle:
    """Construct all 7 independent module services bound to a shared SQLite WAL database."""
    config = load_gate_config(config_path)
    db = RampWalDatabase(db_path)

    ramp_cfg = config.get("ramp_policy", {})
    boot_cfg = config.get("bootstrap_defaults", {})
    brk_cfg = config.get("breaker_policy", {})

    ramp_scheduler = CanaryRampSchedulerService(
        db,
        default_salt=str(ramp_cfg.get("default_salt", "bid_gatekeeper_salt_4118")),
    )
    preperiod_fit = CovariatePreperiodFitService()
    cuped_reducer = CupedVarianceReducerService(db, preperiod_service=preperiod_fit)
    bootstrap_ci = BootstrapCIEngineService(
        BootstrapConfig(
            iterations=int(boot_cfg.get("iterations", 400)),
            confidence_level=float(boot_cfg.get("confidence_level", 0.95)),
            seed=int(boot_cfg.get("seed", 20261204)),
            min_arm_samples=int(boot_cfg.get("min_arm_samples", 6)),
        )
    )
    negative_breaker = NegativeLiftBreakerService(
        policy=BreakerPolicy(
            min_negative_lift_trigger=float(brk_cfg.get("min_negative_lift_trigger", -0.025)),
            severe_negative_lift_trigger=float(brk_cfg.get("severe_negative_lift_trigger", -0.06)),
            max_z_score_for_rollback=float(brk_cfg.get("max_z_score_for_rollback", -1.96)),
            min_promote_lift=float(brk_cfg.get("min_promote_lift", 0.01)),
            ood_mad_multiplier=float(brk_cfg.get("ood_mad_multiplier", 6.5)),
            ood_max_abs_spend=float(brk_cfg.get("ood_max_abs_spend", 50000.0)),
            max_ood_quarantine_ratio=float(brk_cfg.get("max_ood_quarantine_ratio", 0.15)),
            max_ecpm_drop_ratio=float(brk_cfg.get("max_ecpm_drop_ratio", -0.05)),
        ),
        bootstrap_service=bootstrap_ci,
    )
    state_machine = RolloutStateMachineService(db)
    journal = GatekeeperJournalService(
        db=db,
        ramp_scheduler=ramp_scheduler,
        state_machine=state_machine,
        export_dir=export_dir,
    )
    return GatekeeperServiceBundle(
        db=db,
        config=config,
        ramp_scheduler=ramp_scheduler,
        preperiod_fit=preperiod_fit,
        cuped_reducer=cuped_reducer,
        bootstrap_ci=bootstrap_ci,
        negative_breaker=negative_breaker,
        state_machine=state_machine,
        journal=journal,
    )


def parse_observation(raw: dict[str, Any]) -> AuctionObservation:
    """Parse a JSON observation object into an AuctionObservation contract."""
    return AuctionObservation(
        entity_id=str(raw["entity_id"]),
        stratum=str(raw.get("stratum", "default")),
        arm=str(raw["arm"]),
        window_phase=str(raw["window_phase"]),
        obs_ts=int(raw["obs_ts"]),
        covariate_x=float(raw["covariate_x"]),
        outcome_y=float(raw["outcome_y"]),
        spend=float(raw.get("spend", 0.0)),
        ecpm=float(raw.get("ecpm", 0.0)),
    )


def parse_covariate_spec(raw: dict[str, Any]) -> PreperiodCovariateSpec:
    """Parse a JSON covariate_spec object into a PreperiodCovariateSpec contract."""
    return PreperiodCovariateSpec(
        covariate_name=str(raw["covariate_name"]),
        covariate_version=str(raw["covariate_version"]),
        experiment_start_ts=int(raw["experiment_start_ts"]),
        transform_mode=str(raw.get("transform_mode", "raw")),
        winsor_cap=None if raw.get("winsor_cap") is None else float(raw["winsor_cap"]),
        min_preperiod_samples=int(raw.get("min_preperiod_samples", 12)),
        min_covariate_variance=float(raw.get("min_covariate_variance", 1e-12)),
    )


def parse_ramp_plan(payload: dict[str, Any], default_jump_cap: float = 45.0) -> RampPlanSpec:
    """Parse a JSON ramp plan payload into a RampPlanSpec contract."""
    exp_id = str(payload["experiment_id"])
    family = str(payload["strategy_family"])
    windows = tuple(
        RampWindow(
            window_id=str(w["window_id"]),
            experiment_id=str(w.get("experiment_id", exp_id)),
            strategy_family=str(w.get("strategy_family", family)),
            stage_name=str(w["stage_name"]),
            traffic_pct=float(w["traffic_pct"]),
            start_ts=int(w["start_ts"]),
            end_ts=int(w["end_ts"]),
            status=str(w.get("status", "ACTIVE")),
            freeze_reason=str(w.get("freeze_reason", "")),
        )
        for w in payload.get("windows", payload.get("ramp_windows", []))
    )
    return RampPlanSpec(
        experiment_id=exp_id,
        strategy_family=family,
        windows=windows,
        salt=str(payload.get("salt", "bid_gatekeeper_salt_4118")),
        max_single_step_pct_jump=float(payload.get("max_single_step_pct_jump", default_jump_cap)),
    )


def _handle_schedule_post(payload: dict[str, Any], bundle: GatekeeperServiceBundle) -> tuple[int, dict[str, Any]]:
    jump_cap = float(bundle.config.get("ramp_policy", {}).get("max_single_step_pct_jump", 45.0))
    plan = parse_ramp_plan(payload, default_jump_cap=jump_cap)
    decision = bundle.ramp_scheduler.schedule_plan(plan)
    initial_stage_name = str(payload.get("initial_stage", "CANARY_5"))
    snapshot = bundle.state_machine.initialize_rollout(
        plan.experiment_id,
        plan.strategy_family,
        initial_stage=RolloutStage(initial_stage_name),
        actor=str(payload.get("actor", "api_scheduler")),
    )
    return HTTPStatus.CREATED, {
        "schedule": decision.to_dict(),
        "rollout_state": snapshot.to_dict(),
    }


def _handle_evaluate_post(payload: dict[str, Any], bundle: GatekeeperServiceBundle) -> tuple[int, dict[str, Any]]:
    exp_id = str(payload["experiment_id"])
    strategy_family = str(payload.get("strategy_family", "default_bidding"))
    spec = parse_covariate_spec(payload["covariate_spec"])
    pre_obs = tuple(parse_observation(row) for row in payload.get("preperiod_observations", []))
    exp_obs = tuple(parse_observation(row) for row in payload.get("experiment_observations", []))
    strict_iso = bool(payload.get("strict_preperiod_isolation", True))

    cuped_req = CupedEvalRequest(
        experiment_id=exp_id,
        covariate_spec=spec,
        preperiod_observations=pre_obs,
        experiment_observations=exp_obs,
        strict_preperiod_isolation=strict_iso,
    )
    cuped_res = bundle.cuped_reducer.evaluate(cuped_req)

    boot_override: BootstrapConfig | None = None
    if isinstance(payload.get("bootstrap_config"), dict):
        bc = payload["bootstrap_config"]
        boot_override = BootstrapConfig(
            iterations=int(bc.get("iterations", bundle.bootstrap_ci.default_config.iterations)),
            confidence_level=float(bc.get("confidence_level", bundle.bootstrap_ci.default_config.confidence_level)),
            seed=int(bc.get("seed", bundle.bootstrap_ci.default_config.seed)),
            min_arm_samples=int(bc.get("min_arm_samples", bundle.bootstrap_ci.default_config.min_arm_samples)),
        )

    breaker_decision, ci_result = bundle.negative_breaker.evaluate(
        cuped_res,
        bootstrap_config=boot_override,
    )
    propagate = bool(payload.get("propagate", True))
    propagation_dict: dict[str, Any] | None = None
    if propagate:
        outcome = bundle.journal.apply_verdict(
            breaker_decision,
            strategy_family=strategy_family,
            actor=str(payload.get("actor", "api_gatekeeper")),
            auto_promote=bool(payload.get("auto_promote", True)),
            expected_version=payload.get("expected_version"),
        )
        propagation_dict = outcome.to_dict()

    return HTTPStatus.OK, {
        "cuped": cuped_res.to_dict(),
        "bootstrap_ci": ci_result.to_dict(),
        "breaker": breaker_decision.to_dict(),
        "propagation": propagation_dict,
    }


def _handle_transition_post(payload: dict[str, Any], bundle: GatekeeperServiceBundle) -> tuple[int, dict[str, Any]]:
    cmd = TransitionCommand(
        experiment_id=str(payload["experiment_id"]),
        target_stage=RolloutStage(str(payload["target_stage"])),
        expected_version=int(payload["expected_version"]),
        actor=str(payload.get("actor", "api_operator")),
        reason=str(payload.get("reason", "manual_stage_transition")),
        traffic_pct_override=None
        if payload.get("traffic_pct_override") is None
        else float(payload["traffic_pct_override"]),
    )
    receipt = bundle.state_machine.transition_stage(cmd)
    return HTTPStatus.OK, {"transition": receipt.to_dict()}


def _handle_ratio_upgrade_post(
    payload: dict[str, Any], bundle: GatekeeperServiceBundle
) -> tuple[int, dict[str, Any]]:
    command = RatioUpgradeCommand(
        experiment_id=str(payload["experiment_id"]),
        target_traffic_pct=float(payload["target_traffic_pct"]),
        requested_at_ts=int(payload["requested_at_ts"]),
        idempotency_key=str(payload["idempotency_key"]),
        actor=str(payload.get("actor", "api_ratio_upgrade")),
        reason=str(payload.get("reason", "traffic_ratio_increase")),
        cutover_policy=str(payload.get("cutover_policy", "auto")),
    )
    receipt = bundle.ramp_scheduler.upgrade_ratio(command)
    return HTTPStatus.OK, {"receipt": receipt.to_dict()}


def _handle_settle_post(payload: dict[str, Any], bundle: GatekeeperServiceBundle) -> tuple[int, dict[str, Any]]:
    record = bundle.ramp_scheduler.settle_revenue(
        str(payload["experiment_id"]),
        str(payload["request_key"]),
        revenue_amount=float(payload["revenue_amount"]),
        settled_ts=int(payload["settled_ts"]),
    )
    return HTTPStatus.OK, {"assignment": record.to_dict()}


def route_gatekeeper_api(
    method: str,
    raw_path: str,
    body: dict[str, Any] | None,
    bundle: GatekeeperServiceBundle,
) -> tuple[int, dict[str, Any]]:
    """Pure HTTP router mapping (method, path, JSON body) to (status_code, response_dict)."""
    parsed = urlparse(raw_path)
    path = parsed.path.rstrip("/") or "/"
    query = parse_qs(parsed.query)
    verb = method.upper()
    payload = body or {}

    try:
        if verb == "GET" and path == "/healthz":
            return HTTPStatus.OK, {
                "status": "ok",
                "service": "cuped_gatekeeper",
                "journal_mode": bundle.db.journal_mode(),
                "gate_profile": bundle.config.get("gate_profile", "unknown"),
                "cache_entries": bundle.cuped_reducer.cache_size(),
            }

        if verb == "GET" and path == "/routes":
            return HTTPStatus.OK, {"routes": list(API_ROUTE_CATALOG)}

        if path == "/api/ramp/schedule":
            if verb == "GET":
                exp_id = query.get("experiment_id", [None])[0]
                family = query.get("strategy_family", [None])[0]
                active_only = query.get("active_only", ["false"])[0].lower() == "true"
                windows = bundle.ramp_scheduler.list_windows(
                    experiment_id=exp_id,
                    strategy_family=family,
                    active_only=active_only,
                )
                return HTTPStatus.OK, {"windows": [w.to_dict() for w in windows], "count": len(windows)}
            if verb == "POST":
                return _handle_schedule_post(payload, bundle)
            return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "METHOD_NOT_ALLOWED"}

        if path == "/api/cuped/evaluate":
            if verb == "POST":
                return _handle_evaluate_post(payload, bundle)
            return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "METHOD_NOT_ALLOWED"}

        if path == "/api/ramp/transition":
            if verb == "GET":
                exp_id = query.get("experiment_id", [None])[0]
                if not exp_id:
                    return HTTPStatus.BAD_REQUEST, {"error": "MISSING_EXPERIMENT_ID"}
                state = bundle.state_machine.get_state(exp_id)
                if state is None:
                    return HTTPStatus.NOT_FOUND, {"error": "ROLLOUT_NOT_FOUND", "experiment_id": exp_id}
                history = bundle.state_machine.list_transitions(exp_id)
                return HTTPStatus.OK, {"state": state.to_dict(), "transitions": history}
            if verb == "POST":
                return _handle_transition_post(payload, bundle)
            return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "METHOD_NOT_ALLOWED"}

        if path == "/api/ramp/ratio-upgrade":
            if verb == "POST":
                return _handle_ratio_upgrade_post(payload, bundle)
            return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "METHOD_NOT_ALLOWED"}

        if path == "/api/ramp/settle":
            if verb == "POST":
                return _handle_settle_post(payload, bundle)
            return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "METHOD_NOT_ALLOWED"}

        if path == "/api/ramp/assignment":
            if verb == "GET":
                exp_id = query.get("experiment_id", [None])[0]
                request_key = query.get("request_key", [None])[0]
                if not exp_id or not request_key:
                    return HTTPStatus.BAD_REQUEST, {"error": "MISSING_ASSIGNMENT_KEY"}
                record = bundle.ramp_scheduler.get_assignment(exp_id, request_key)
                if record is None:
                    return HTTPStatus.NOT_FOUND, {"error": "ASSIGNMENT_NOT_FOUND"}
                return HTTPStatus.OK, {"assignment": record.to_dict()}
            return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "METHOD_NOT_ALLOWED"}

        if path == "/api/ramp/window-audit":
            if verb == "GET":
                window_id = query.get("window_id", [None])[0]
                if not window_id:
                    return HTTPStatus.BAD_REQUEST, {"error": "MISSING_WINDOW_ID"}
                audit = bundle.ramp_scheduler.audit_window_closure(window_id)
                return HTTPStatus.OK, {"audit": audit.to_dict()}
            return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "METHOD_NOT_ALLOWED"}

        if path == "/api/journal":
            if verb == "GET":
                exp_id = query.get("experiment_id", [None])[0]
                action = query.get("action", [None])[0]
                limit = int(query.get("limit", ["50"])[0])
                records = bundle.journal.query_journal(
                    JournalQueryFilter(experiment_id=exp_id, action=action, limit=limit)
                )
                integrity = bundle.journal.verify_integrity()
                return HTTPStatus.OK, {
                    "entries": [r.to_dict() for r in records],
                    "count": len(records),
                    "integrity": integrity.to_dict(),
                }
            return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "METHOD_NOT_ALLOWED"}

        return HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": path}
    except GatekeeperError as exc:
        conflict_codes = {
            "RAMP_WINDOW_OVERLAP",
            "STALE_ROLLOUT_VERSION",
            "UPGRADE_ID_CONFLICT",
            "RATIO_NOT_INCREASE",
            "WINDOW_STATE_INVALID",
        }
        status = HTTPStatus.CONFLICT if exc.code in conflict_codes else HTTPStatus.UNPROCESSABLE_ENTITY
        return status, {"error": exc.code, "message": exc.message, "details": exc.details}
    except (KeyError, ValueError, TypeError) as exc:
        return HTTPStatus.BAD_REQUEST, {"error": "INVALID_REQUEST", "message": str(exc)}


def make_http_handler(bundle: GatekeeperServiceBundle) -> type[BaseHTTPRequestHandler]:
    """Build a ThreadingHTTPServer handler class closed over a GatekeeperServiceBundle."""

    class GatekeeperHTTPHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
            self.send_response(int(status_code))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _read_json_body(self) -> dict[str, Any] | None:
            content_len = int(self.headers.get("Content-Length", "0"))
            if content_len <= 0:
                return None
            raw = self.rfile.read(content_len)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            status, payload = route_gatekeeper_api("GET", self.path, None, bundle)
            self._send_json(status, payload)

        def do_POST(self) -> None:  # noqa: N802
            try:
                body = self._read_json_body()
            except json.JSONDecodeError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_JSON", "message": str(exc)})
                return
            status, payload = route_gatekeeper_api("POST", self.path, body, bundle)
            self._send_json(status, payload)

        def log_message(self, format_str: str, *args: Any) -> None:
            return

    return GatekeeperHTTPHandler


def serve_api(
    host: str,
    port: int,
    *,
    db_path: str | Path,
    config_path: str | Path | None = None,
    export_dir: str | Path | None = None,
) -> None:
    """Start the ThreadingHTTPServer serving CUPED gatekeeper JSON endpoints."""
    bundle = build_service_bundle(db_path, config_path=config_path, export_dir=export_dir)
    server = ThreadingHTTPServer((host, port), make_http_handler(bundle))
    try:
        server.serve_forever()
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CUPED Gatekeeper stdlib HTTP API server")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host")
    parser.add_argument("--port", type=int, default=8000, help="Bind port")
    parser.add_argument(
        "--db",
        default=os.environ.get("GATEKEEPER_DB_PATH", str(Path(tempfile.gettempdir()) / "cuped_gatekeeper.sqlite3")),
        help="SQLite WAL database path",
    )
    parser.add_argument("--config", default=os.environ.get("GATEKEEPER_CONFIG_PATH"), help="Config JSON path")
    parser.add_argument("--export-dir", default=os.environ.get("GATEKEEPER_EXPORT_DIR"), help="Verdict manifest directory")
    args = parser.parse_args(argv)
    serve_api(args.host, args.port, db_path=args.db, config_path=args.config, export_dir=args.export_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
