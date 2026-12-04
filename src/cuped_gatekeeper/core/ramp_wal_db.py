"""SQLite WAL state store, atomic JSON manifest writer, and domain exception hierarchy."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class GatekeeperError(Exception):
    """Base exception for ad bidding CUPED gatekeeper failures."""

    code: str = "GATEKEEPER_ERROR"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class RampOverlapError(GatekeeperError):
    """Raised when canary ramp windows overlap within the same strategy family (TRAP-25)."""

    code = "RAMP_WINDOW_OVERLAP"


class StaleRolloutVersionError(GatekeeperError):
    """Raised when an optimistic-locked rollout transition carries a stale version (TRAP-26)."""

    code = "STALE_ROLLOUT_VERSION"


class PreperiodLeakageError(GatekeeperError):
    """Raised when treatment-period records leak into pre-period theta fitting (TRAP-42)."""

    code = "PREPERIOD_LEAKAGE"


class InvalidSampleError(GatekeeperError):
    """Raised when auction observation payloads violate required numeric or schema bounds."""

    code = "INVALID_SAMPLE"


class BreakerThresholdError(GatekeeperError):
    """Raised when negative-lift breaker policy parameters are misconfigured."""

    code = "BREAKER_THRESHOLD_INVALID"


class UpgradeIdConflictError(GatekeeperError):
    """Raised when an idempotency key is reused for a different ratio-upgrade payload (TRAP-56)."""

    code = "UPGRADE_ID_CONFLICT"


class WindowStateError(GatekeeperError):
    """Raised when a ratio upgrade targets a window that is not open/ACTIVE for cutover (TRAP-55)."""

    code = "WINDOW_STATE_INVALID"


class RatioIncreaseError(GatekeeperError):
    """Raised when a ratio upgrade does not increase the currently effective traffic ratio."""

    code = "RATIO_NOT_INCREASE"


class AssignmentNotFoundError(GatekeeperError):
    """Raised when settling revenue for a request that was never admitted to the experiment."""

    code = "ASSIGNMENT_NOT_FOUND"


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp with second precision."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def canonical_config_hash(payload: dict[str, Any]) -> str:
    """Compute a stable SHA-256 hex digest for canonicalized JSON configuration dictionaries."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def atomic_write_json(target_path: str | Path, payload: dict[str, Any]) -> Path:
    """Persist JSON atomically via temp file + fsync + os.replace to prevent torn manifests."""
    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return target


def load_gate_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load gatekeeper policy JSON from explicit path, env var, or repository default."""
    candidates: list[Path] = []
    if config_path is not None:
        candidates.append(Path(config_path))
    env_path = os.environ.get("GATEKEEPER_CONFIG_PATH")
    if env_path:
        candidates.append(Path(env_path))
    repo_default = Path(__file__).resolve().parents[3] / "configs" / "cuped_gates.json"
    candidates.append(repo_default)
    for candidate in candidates:
        if candidate.is_file():
            return json.loads(candidate.read_text(encoding="utf-8"))
    raise GatekeeperError("Unable to locate cuped_gates.json configuration file")


SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS ramp_windows (
        window_id TEXT PRIMARY KEY,
        experiment_id TEXT NOT NULL,
        strategy_family TEXT NOT NULL,
        stage_name TEXT NOT NULL,
        traffic_pct REAL NOT NULL,
        start_ts INTEGER NOT NULL,
        end_ts INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'ACTIVE',
        freeze_reason TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_ramp_family_time
    ON ramp_windows (strategy_family, start_ts, end_ts)
    """,
    """
    CREATE TABLE IF NOT EXISTS rollout_states (
        experiment_id TEXT PRIMARY KEY,
        strategy_family TEXT NOT NULL,
        stage TEXT NOT NULL,
        traffic_pct REAL NOT NULL,
        version INTEGER NOT NULL,
        last_reason TEXT NOT NULL,
        updated_by TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rollout_transitions (
        transition_id TEXT PRIMARY KEY,
        experiment_id TEXT NOT NULL,
        from_stage TEXT NOT NULL,
        to_stage TEXT NOT NULL,
        expected_version INTEGER NOT NULL,
        new_version INTEGER NOT NULL,
        actor TEXT NOT NULL,
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cuped_cache_meta (
        cache_key TEXT PRIMARY KEY,
        experiment_id TEXT NOT NULL,
        covariate_spec_hash TEXT NOT NULL,
        theta REAL NOT NULL,
        variance_reduction_pct REAL NOT NULL,
        adjusted_lift REAL NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS gatekeeper_journal (
        seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
        verdict_id TEXT NOT NULL UNIQUE,
        experiment_id TEXT NOT NULL,
        strategy_family TEXT NOT NULL,
        action TEXT NOT NULL,
        from_stage TEXT NOT NULL,
        to_stage TEXT NOT NULL,
        rollout_version INTEGER NOT NULL,
        frozen_windows INTEGER NOT NULL,
        adjusted_lift REAL NOT NULL,
        ci_lower REAL,
        ci_upper REAL,
        ood_quarantined INTEGER NOT NULL,
        prev_hash TEXT NOT NULL,
        entry_hash TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ramp_ratio_epochs (
        epoch_id TEXT PRIMARY KEY,
        experiment_id TEXT NOT NULL,
        strategy_family TEXT NOT NULL,
        window_id TEXT NOT NULL,
        ratio_pct REAL NOT NULL,
        start_ts INTEGER NOT NULL,
        end_ts INTEGER,
        status TEXT NOT NULL,
        upgrade_id TEXT,
        created_at TEXT NOT NULL,
        UNIQUE (window_id, start_ts)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_ratio_epochs_window
    ON ramp_ratio_epochs (window_id, start_ts)
    """,
    """
    CREATE TABLE IF NOT EXISTS ramp_ratio_upgrades (
        upgrade_id TEXT PRIMARY KEY,
        experiment_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        cutover_mode TEXT NOT NULL,
        previous_ratio_pct REAL NOT NULL,
        new_ratio_pct REAL NOT NULL,
        cutover_ts INTEGER NOT NULL,
        sealed_window_id TEXT,
        sealed_epoch_id TEXT,
        sealed_window_counts_json TEXT NOT NULL,
        successor_window_id TEXT,
        successor_epoch_id TEXT,
        affected_in_flight_assignments INTEGER NOT NULL,
        in_flight_policy TEXT NOT NULL,
        requested_at_ts INTEGER NOT NULL,
        actor TEXT NOT NULL,
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE (experiment_id, idempotency_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS request_assignments (
        experiment_id TEXT NOT NULL,
        request_key TEXT NOT NULL,
        window_id TEXT NOT NULL,
        epoch_id TEXT NOT NULL,
        bucket_id INTEGER NOT NULL,
        arm TEXT NOT NULL,
        ratio_pct REAL NOT NULL,
        admitted_ts INTEGER NOT NULL,
        effective_end_ts INTEGER NOT NULL DEFAULT 0,
        revenue_settled INTEGER NOT NULL DEFAULT 0,
        revenue_amount REAL NOT NULL DEFAULT 0.0,
        settlement_ts INTEGER,
        settled_epoch_id TEXT,
        settlement_count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (experiment_id, request_key)
    )
    """,
)


class RampWalDatabase:
    """Thread-safe SQLite WAL persistence wrapper shared across gatekeeper modules."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize_schema()

    def connect(self) -> sqlite3.Connection:
        """Open a configured SQLite connection with WAL journaling and row dict access."""
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _initialize_schema(self) -> None:
        with self.transaction() as conn:
            for statement in SCHEMA_STATEMENTS:
                conn.execute(statement)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run statements inside an IMMEDIATE transaction for serialized write safety."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def fetch_all(self, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """Execute a read query and return all rows as plain dictionaries."""
        conn = self.connect()
        try:
            cursor = conn.execute(query, params)
            return [dict(row) for row in cursor.fetchall()]
        finally:
            conn.close()

    def fetch_one(self, query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        """Execute a read query and return a single dictionary row or None."""
        conn = self.connect()
        try:
            cursor = conn.execute(query, params)
            row = cursor.fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def journal_mode(self) -> str:
        """Inspect active SQLite journal mode for diagnostics and health checks."""
        conn = self.connect()
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else "unknown"
        finally:
            conn.close()
