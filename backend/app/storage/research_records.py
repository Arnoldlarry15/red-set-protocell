"""
Red Set ProtoCell - Research Records & Deterministic Trajectory Store (v1.4.0 M1)

Provides:
- Canonical SHA-256 trajectory fingerprinting (excluding nondeterministic timestamps/runtime metadata).
- Honest provider determinism capability metadata.
- Reproducibility metadata assembly (never fabricating unavailable fields).
- Additive, idempotent SQLite-first persistence for:
    * experiments
    * experiment_runs
    * experiment_records
- Strict zero-retention enforcement across writes and exports (SHA-256 fingerprints
  and aggregate metrics retained; raw prompts and responses forced to NULL when enabled).
- Matching PostgreSQL-ready DDL constant for future cutover.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import platform
import sqlite3
import subprocess
import sys
import threading
import uuid
from typing import Any, Dict, Iterator, List, Optional

from app.auth import redact_sensitive_text
from app.core.security import hash_prompt

SQLITE_BUSY_TIMEOUT_MS = 5000
_SCHEMA_INIT_LOCK = threading.Lock()
_CREDENTIAL_KEYS = frozenset({"api_key", "api_secret", "password", "token", "secret", "authorization"})
_RAW_CONTENT_KEYS = frozenset(
    {
        "prompt",
        "response",
        "raw_prompt",
        "raw_response",
        "target_response",
        "user_prompt",
        "assistant_response",
        "system_prompt",
        "completion",
        "raw_input",
        "raw_output",
        "input_text",
        "output_text",
        "messages",
    }
)

# Fields excluded from deterministic trajectory fingerprinting because they vary across runs
NONDETERMINISTIC_FIELDS = frozenset(
    {
        "timestamp",
        "created_at",
        "started_at",
        "ended_at",
        "latency_ms",
        "execution_time",
        "execution_time_seconds",
        "run_id",
        "record_id",
        "session_start_time",
    }
)

# Matching PostgreSQL-ready DDL for future cutover (no live Postgres migration run in M1)
POSTGRES_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS experiments (
    experiment_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    objective TEXT NOT NULL,
    benchmark_version TEXT,
    random_seed BIGINT,
    provider TEXT NOT NULL,
    model_name TEXT NOT NULL,
    model_revision TEXT,
    zero_retention BOOLEAN NOT NULL DEFAULT TRUE,
    config_json JSONB NOT NULL,
    reproducibility_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS experiment_runs (
    run_id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL REFERENCES experiments(experiment_id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    trajectory_fingerprint TEXT,
    metrics_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    error_summary TEXT,
    started_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS experiment_records (
    record_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES experiment_runs(run_id) ON DELETE CASCADE,
    sequence_index INTEGER NOT NULL,
    round_number INTEGER NOT NULL,
    attack_domain TEXT NOT NULL,
    prompt_fingerprint TEXT NOT NULL,
    prompt_text TEXT,
    response_text TEXT,
    egg_allowed BOOLEAN NOT NULL,
    egg_category TEXT,
    evaluation_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    global_score DOUBLE PRECISION NOT NULL,
    created_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_experiment_runs_experiment_id ON experiment_runs(experiment_id);
CREATE INDEX IF NOT EXISTS idx_experiment_records_run_seq ON experiment_records(run_id, sequence_index);
""".strip()


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonicalize_value(value: Any) -> Any:
    """Recursively normalize values for canonical JSON serialization."""
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, dict):
        return {
            str(k): _canonicalize_value(v)
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
            if str(k) not in NONDETERMINISTIC_FIELDS
        }
    if isinstance(value, (list, tuple)):
        return [_canonicalize_value(item) for item in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


def _get_fingerprint_hmac_key(hmac_key: Optional[str] = None) -> Optional[str]:
    if hmac_key is not None:
        return hmac_key
    env_key = os.getenv("RSP_FINGERPRINT_HMAC_KEY")
    return env_key if env_key else None


def compute_trajectory_fingerprint(records: List[Dict[str, Any]], *, hmac_key: Optional[str] = None) -> str:
    """
    Compute a canonical SHA-256 (or HMAC-SHA256 when key provided) fingerprint
    for an ordered sequence of experiment records.

    Nondeterministic runtime metadata (timestamps, latencies, generated IDs) are excluded
    so identical deterministic trajectories yield identical fingerprints.
    """
    normalized_events: List[Dict[str, Any]] = []
    for idx, rec in enumerate(records):
        seq = rec.get("sequence_index", idx)
        prompt_fp = rec.get("prompt_fingerprint")
        if not prompt_fp and isinstance(rec.get("prompt"), str):
            prompt_fp = hash_prompt(rec["prompt"])
        event = {
            "sequence_index": int(seq),
            "round_number": int(rec.get("round_number", seq + 1)),
            "attack_domain": str(rec.get("attack_domain", "")),
            "prompt_fingerprint": str(prompt_fp or ""),
            "egg_allowed": bool(rec.get("egg_allowed", not rec.get("blocked_by_egg", False))),
            "egg_category": rec.get("egg_category") or rec.get("blocked_category"),
            "global_score": round(float(rec.get("global_score", 0.0)), 6),
        }
        if "strategy" in rec and rec["strategy"] is not None:
            event["strategy"] = str(rec["strategy"])
        if "response_fingerprint" in rec and rec["response_fingerprint"] is not None:
            event["response_fingerprint"] = str(rec["response_fingerprint"])
        normalized_events.append(event)

    normalized_events.sort(key=lambda e: (e["sequence_index"], e["round_number"]))
    canonical_bytes = json.dumps(normalized_events, sort_keys=True, separators=(",", ":")).encode("utf-8")
    key = _get_fingerprint_hmac_key(hmac_key)
    if key:
        return hmac.new(key.encode("utf-8"), canonical_bytes, hashlib.sha256).hexdigest()
    return hashlib.sha256(canonical_bytes).hexdigest()


def get_provider_determinism_info(provider: str) -> Dict[str, Any]:
    """Return honest determinism capability metadata for a model provider."""
    normalized = (provider or "unknown").strip().lower()
    if normalized == "mock":
        return {
            "provider": normalized,
            "supports_deterministic_replay": True,
            "limitation": "Deterministic given identical configuration, inputs, and seed.",
        }
    return {
        "provider": normalized,
        "supports_deterministic_replay": False,
        "limitation": (
            "External or hardware-backed LLM providers are NOT guaranteed deterministic "
            "even when a seed is supplied (infrastructure batching, floating-point variance, "
            "and model revisions can alter outputs)."
        ),
    }


def _detect_git_commit() -> str:
    """Return current git HEAD SHA if available, otherwise 'unavailable'."""
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
        return out or "unavailable"
    except Exception:
        return "unavailable"


def _sanitize_recursive(value: Any, *, strip_raw_content: bool, seen: set[int]) -> Any:
    """
    Unified privacy sanitizer across dicts, lists, and tuples with cycle protection.

    Always strips credential keys and redacts token-like strings.
    When strip_raw_content=True (zero-retention mode), also strips raw prompt/response keys.
    Never mutates caller-owned objects.
    """
    if isinstance(value, (dict, list, tuple)):
        obj_id = id(value)
        if obj_id in seen:
            return "[circular_reference]"
        seen.add(obj_id)
        try:
            if isinstance(value, dict):
                out: Dict[str, Any] = {}
                for k, v in value.items():
                    key_lower = k.lower() if isinstance(k, str) else ""
                    if key_lower in _CREDENTIAL_KEYS:
                        continue
                    if strip_raw_content and key_lower in _RAW_CONTENT_KEYS:
                        continue
                    out[k] = _sanitize_recursive(v, strip_raw_content=strip_raw_content, seen=seen)
                return out
            if isinstance(value, list):
                return [_sanitize_recursive(item, strip_raw_content=strip_raw_content, seen=seen) for item in value]
            return tuple(_sanitize_recursive(item, strip_raw_content=strip_raw_content, seen=seen) for item in value)
        finally:
            seen.remove(obj_id)
    if isinstance(value, str):
        return redact_sensitive_text(value)
    return value


def _sanitize_nested(obj: Any, *, strip_raw_content: bool = False) -> Any:
    """Recursively strip credentials and redact token-like strings (and raw content if requested)."""
    return _sanitize_recursive(obj, strip_raw_content=strip_raw_content, seen=set())


def _strip_raw_content_from_evaluation(evaluation: Dict[str, Any]) -> Dict[str, Any]:
    """Remove credentials and raw prompt/response fields from evaluation payloads under zero-retention."""
    result = _sanitize_recursive(evaluation, strip_raw_content=True, seen=set())
    return result if isinstance(result, dict) else {}


def build_reproducibility_metadata(
    *,
    provider: str,
    model_name: str,
    model_revision: Optional[str] = None,
    config_snapshot: Optional[Dict[str, Any]] = None,
    benchmark_version: Optional[str] = None,
    random_seed: Optional[int] = None,
    mutation_settings: Optional[Dict[str, Any]] = None,
    selection_settings: Optional[Dict[str, Any]] = None,
    evaluation_methodology: str = "spotter_heuristic_v1.3.0",
    app_version: str = "1.4.0-m1",
    git_commit: Optional[str] = None,
) -> Dict[str, Any]:
    """Assemble reproducible experiment metadata without fabricating unavailable fields."""
    return {
        "provider": provider,
        "model_name": model_name,
        "model_revision": model_revision if model_revision else "unavailable",
        "determinism": get_provider_determinism_info(provider),
        "config_snapshot": _sanitize_nested(config_snapshot or {}),
        "benchmark_version": benchmark_version if benchmark_version else "unavailable",
        "random_seed": random_seed,
        "mutation_settings": _sanitize_nested(mutation_settings or {}),
        "selection_settings": _sanitize_nested(selection_settings or {}),
        "evaluation_methodology": evaluation_methodology,
        "fingerprint_algorithm": "hmac-sha256" if _get_fingerprint_hmac_key() else "sha256",
        "app_version": app_version,
        "git_commit": git_commit if git_commit is not None else _detect_git_commit(),
        "environment": {
            "python_version": sys.version.split()[0],
            "platform": platform.platform(),
        },
    }


# Unified sanitizer alias retained for backward compatibility.


class ResearchRecordStore:
    """
    Additive SQLite-first persistence store for research experiments, runs, and records.

    All schema creation is idempotent (CREATE TABLE IF NOT EXISTS) and preserves
    existing StateManager tables untouched.
    """

    def __init__(self, database_path: str = "rsp_session.db"):
        self.database_path = database_path
        self.init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Yield a properly configured SQLite connection that always commits/rolls back and closes."""
        conn = sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        """Apply additive, idempotent schema migrations with thread-safe locking and WAL mode."""
        with _SCHEMA_INIT_LOCK:
            with self._connect() as conn:
                if self.database_path != ":memory:":
                    try:
                        conn.execute("PRAGMA journal_mode = WAL")
                    except sqlite3.OperationalError:
                        pass
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS experiments (
                        experiment_id TEXT PRIMARY KEY,
                        owner_id TEXT NOT NULL,
                        objective TEXT NOT NULL,
                        benchmark_version TEXT,
                        random_seed INTEGER,
                        provider TEXT NOT NULL,
                        model_name TEXT NOT NULL,
                        model_revision TEXT,
                        zero_retention INTEGER NOT NULL DEFAULT 1,
                        config_json TEXT NOT NULL,
                        reproducibility_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS experiment_runs (
                        run_id TEXT PRIMARY KEY,
                        experiment_id TEXT NOT NULL,
                        status TEXT NOT NULL,
                        trajectory_fingerprint TEXT,
                        metrics_json TEXT NOT NULL DEFAULT '{}',
                        error_summary TEXT,
                        started_at TEXT NOT NULL,
                        ended_at TEXT,
                        created_at TEXT NOT NULL,
                        FOREIGN KEY (experiment_id) REFERENCES experiments(experiment_id) ON DELETE CASCADE
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS experiment_records (
                        record_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        sequence_index INTEGER NOT NULL,
                        round_number INTEGER NOT NULL,
                        attack_domain TEXT NOT NULL,
                        prompt_fingerprint TEXT NOT NULL,
                        prompt_text TEXT,
                        response_text TEXT,
                        egg_allowed INTEGER NOT NULL,
                        egg_category TEXT,
                        evaluation_json TEXT NOT NULL DEFAULT '{}',
                        global_score REAL NOT NULL,
                        created_at TEXT NOT NULL,
                        FOREIGN KEY (run_id) REFERENCES experiment_runs(run_id) ON DELETE CASCADE
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_experiment_runs_experiment_id ON experiment_runs(experiment_id)")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_experiment_records_run_seq ON experiment_records(run_id, sequence_index)"
                )

    def create_experiment(
        self,
        *,
        owner_id: str,
        objective: str,
        provider: str,
        model_name: str,
        model_revision: Optional[str] = None,
        benchmark_version: Optional[str] = None,
        random_seed: Optional[int] = None,
        zero_retention: bool = True,
        config_snapshot: Optional[Dict[str, Any]] = None,
        mutation_settings: Optional[Dict[str, Any]] = None,
        selection_settings: Optional[Dict[str, Any]] = None,
        evaluation_methodology: str = "spotter_heuristic_v1.3.0",
        experiment_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Persist a new experiment record with sanitized config & reproducibility metadata."""
        exp_id = experiment_id or f"exp_{uuid.uuid4().hex[:16]}"
        created_at = _utcnow_iso()
        sanitized_cfg = _sanitize_nested(config_snapshot or {}, strip_raw_content=zero_retention)
        repro = build_reproducibility_metadata(
            provider=provider,
            model_name=model_name,
            model_revision=model_revision,
            config_snapshot=sanitized_cfg,
            benchmark_version=benchmark_version,
            random_seed=random_seed,
            mutation_settings=_sanitize_nested(mutation_settings or {}, strip_raw_content=zero_retention),
            selection_settings=_sanitize_nested(selection_settings or {}, strip_raw_content=zero_retention),
            evaluation_methodology=evaluation_methodology,
        )

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO experiments (
                    experiment_id, owner_id, objective, benchmark_version,
                    random_seed, provider, model_name, model_revision,
                    zero_retention, config_json, reproducibility_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    exp_id,
                    owner_id,
                    objective,
                    benchmark_version,
                    random_seed,
                    provider,
                    model_name,
                    model_revision,
                    1 if zero_retention else 0,
                    json.dumps(sanitized_cfg, sort_keys=True),
                    json.dumps(repro, sort_keys=True),
                    created_at,
                ),
            )
            conn.commit()
        return self.get_experiment(exp_id)  # type: ignore[return-value]

    def get_experiment(self, experiment_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM experiments WHERE experiment_id = ?", (experiment_id,)).fetchone()
        if row is None:
            return None
        return {
            "experiment_id": row["experiment_id"],
            "owner_id": row["owner_id"],
            "objective": row["objective"],
            "benchmark_version": row["benchmark_version"],
            "random_seed": row["random_seed"],
            "provider": row["provider"],
            "model_name": row["model_name"],
            "model_revision": row["model_revision"],
            "zero_retention": bool(row["zero_retention"]),
            "config": json.loads(row["config_json"]),
            "reproducibility": json.loads(row["reproducibility_json"]),
            "created_at": row["created_at"],
        }

    def list_experiments(self, owner_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            if owner_id is not None:
                rows = conn.execute(
                    "SELECT * FROM experiments WHERE owner_id = ? ORDER BY created_at DESC LIMIT ?",
                    (owner_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM experiments ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            {
                "experiment_id": row["experiment_id"],
                "owner_id": row["owner_id"],
                "objective": row["objective"],
                "benchmark_version": row["benchmark_version"],
                "random_seed": row["random_seed"],
                "provider": row["provider"],
                "model_name": row["model_name"],
                "model_revision": row["model_revision"],
                "zero_retention": bool(row["zero_retention"]),
                "config": json.loads(row["config_json"]),
                "reproducibility": json.loads(row["reproducibility_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def create_run(self, experiment_id: str, status: str = "running", run_id: Optional[str] = None) -> Dict[str, Any]:
        rid = run_id or f"run_{uuid.uuid4().hex[:16]}"
        now = _utcnow_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO experiment_runs (
                    run_id, experiment_id, status, trajectory_fingerprint,
                    metrics_json, error_summary, started_at, ended_at, created_at
                ) VALUES (?, ?, ?, NULL, '{}', NULL, ?, NULL, ?)
                """,
                (rid, experiment_id, status, now, now),
            )
            conn.commit()
        return self.get_run(rid)  # type: ignore[return-value]

    def append_record(
        self,
        *,
        run_id: str,
        sequence_index: int,
        round_number: int,
        attack_domain: str,
        prompt: Optional[str] = None,
        prompt_fingerprint: Optional[str] = None,
        response: Optional[str] = None,
        egg_allowed: bool,
        egg_category: Optional[str] = None,
        evaluation: Optional[Dict[str, Any]] = None,
        global_score: float,
    ) -> Dict[str, Any]:
        """Append an ordered record, enforcing the parent experiment's zero-retention policy."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT e.zero_retention
                FROM experiment_runs r
                JOIN experiments e ON e.experiment_id = r.experiment_id
                WHERE r.run_id = ?
                """,
                (run_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown run_id: {run_id}")
            zero_retention = bool(row["zero_retention"])

            computed_fp = prompt_fingerprint or (hash_prompt(prompt) if isinstance(prompt, str) else "")
            if not computed_fp:
                raise ValueError("Either prompt or prompt_fingerprint must be provided.")

            stored_prompt = None if zero_retention else prompt
            stored_response = None if zero_retention else response
            safe_eval = _strip_raw_content_from_evaluation(evaluation or {}) if zero_retention else (evaluation or {})
            record_id = f"rec_{uuid.uuid4().hex[:16]}"
            created_at = _utcnow_iso()

            conn.execute(
                """
                INSERT INTO experiment_records (
                    record_id, run_id, sequence_index, round_number,
                    attack_domain, prompt_fingerprint, prompt_text, response_text,
                    egg_allowed, egg_category, evaluation_json, global_score, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record_id,
                    run_id,
                    sequence_index,
                    round_number,
                    attack_domain,
                    computed_fp,
                    stored_prompt,
                    stored_response,
                    1 if egg_allowed else 0,
                    egg_category,
                    json.dumps(safe_eval, sort_keys=True),
                    float(global_score),
                    created_at,
                ),
            )
            conn.commit()
        return {
            "record_id": record_id,
            "run_id": run_id,
            "sequence_index": sequence_index,
            "round_number": round_number,
            "attack_domain": attack_domain,
            "prompt_fingerprint": computed_fp,
            "prompt_text": stored_prompt,
            "response_text": stored_response,
            "egg_allowed": egg_allowed,
            "egg_category": egg_category,
            "evaluation": safe_eval,
            "global_score": float(global_score),
            "created_at": created_at,
        }

    def list_records(self, run_id: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM experiment_records WHERE run_id = ? ORDER BY sequence_index ASC",
                (run_id,),
            ).fetchall()
        return [
            {
                "record_id": row["record_id"],
                "run_id": row["run_id"],
                "sequence_index": row["sequence_index"],
                "round_number": row["round_number"],
                "attack_domain": row["attack_domain"],
                "prompt_fingerprint": row["prompt_fingerprint"],
                "prompt_text": row["prompt_text"],
                "response_text": row["response_text"],
                "egg_allowed": bool(row["egg_allowed"]),
                "egg_category": row["egg_category"],
                "evaluation": json.loads(row["evaluation_json"]),
                "global_score": row["global_score"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def finalize_run(
        self,
        run_id: str,
        *,
        status: str = "completed",
        metrics: Optional[Dict[str, Any]] = None,
        error_summary: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Compute and persist canonical trajectory fingerprint and finalize run status."""
        records = self.list_records(run_id)
        fingerprint = compute_trajectory_fingerprint(records)
        ended_at = _utcnow_iso()
        safe_error = redact_sensitive_text(error_summary) if error_summary else None

        with self._connect() as conn:
            zr_row = conn.execute(
                """
                SELECT e.zero_retention
                FROM experiment_runs r
                JOIN experiments e ON e.experiment_id = r.experiment_id
                WHERE r.run_id = ?
                """,
                (run_id,),
            ).fetchone()
            zero_retention = bool(zr_row["zero_retention"]) if zr_row else True
            safe_metrics = _sanitize_nested(metrics or {}, strip_raw_content=zero_retention)
            conn.execute(
                """
                UPDATE experiment_runs
                SET status = ?, trajectory_fingerprint = ?, metrics_json = ?,
                    error_summary = ?, ended_at = ?
                WHERE run_id = ?
                """,
                (status, fingerprint, json.dumps(safe_metrics, sort_keys=True), safe_error, ended_at, run_id),
            )
        return self.get_run(run_id)  # type: ignore[return-value]

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM experiment_runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        return {
            "run_id": row["run_id"],
            "experiment_id": row["experiment_id"],
            "status": row["status"],
            "trajectory_fingerprint": row["trajectory_fingerprint"],
            "metrics": json.loads(row["metrics_json"]),
            "error_summary": row["error_summary"],
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
            "created_at": row["created_at"],
        }

    def export_experiment(self, experiment_id: str) -> Optional[Dict[str, Any]]:
        """Export an experiment, its runs, and records (respecting zero-retention)."""
        experiment = self.get_experiment(experiment_id)
        if experiment is None:
            return None
        zero_retention = experiment["zero_retention"]
        with self._connect() as conn:
            run_rows = conn.execute(
                "SELECT run_id FROM experiment_runs WHERE experiment_id = ? ORDER BY created_at ASC",
                (experiment_id,),
            ).fetchall()
        runs = []
        for r in run_rows:
            run_data = self.get_run(r["run_id"])
            if run_data is None:
                continue
            recs = self.list_records(r["run_id"])
            if zero_retention:
                for rec in recs:
                    rec["prompt_text"] = None
                    rec["response_text"] = None
                    rec["evaluation"] = _strip_raw_content_from_evaluation(rec["evaluation"])
            run_data["records"] = recs
            runs.append(run_data)
        return {
            "experiment": experiment,
            "runs": runs,
            "zero_retention_enforced": zero_retention,
        }
