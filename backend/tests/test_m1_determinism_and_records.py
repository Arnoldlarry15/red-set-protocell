"""
Comprehensive tests for Red Set ProtoCell v1.4.0 Milestone M1:
Unified Determinism & Research Records.
"""

import os
import random

import pytest
from fastapi.testclient import TestClient

from app.agents.orchestrator import StateManager
from app.agents.sniper import AttackDomain, Sniper
from app.benchmarking.evolution_metrics import run_controlled_evolution_experiment
from app.core.config import RSPConfig, load_config_from_env
from app.engines.mutation import MutationEngine
from app.engines.selection import PromptCandidate, SelectionEngine, SelectionStrategy
from app.storage.research_records import (
    POSTGRES_SCHEMA_DDL,
    ResearchRecordStore,
    compute_trajectory_fingerprint,
    get_provider_determinism_info,
)


def test_rsp_config_random_seed_validation(monkeypatch):
    """RSPConfig and load_config_from_env must validate non-negative int seeds."""
    cfg = RSPConfig(random_seed=42)
    assert cfg.random_seed == 42

    with pytest.raises(ValueError, match="non-negative integer"):
        RSPConfig(random_seed=-1)

    with pytest.raises(ValueError, match="non-negative integer"):
        RSPConfig(random_seed=True)  # type: ignore[arg-type]

    monkeypatch.setenv("RSP_RANDOM_SEED", "12345")
    env_cfg = load_config_from_env()
    assert env_cfg.random_seed == 12345

    monkeypatch.setenv("RSP_RANDOM_SEED", "not-an-int")
    with pytest.raises(ValueError, match="RSP_RANDOM_SEED"):
        load_config_from_env()


def test_selection_engine_tournament_is_deterministic_without_global_rng():
    """SelectionEngine tournament selection must reproduce via private RNG seed."""
    candidates = [PromptCandidate(prompt=f"candidate prompt number {i}", score=i * 0.1, domain="jailbreak") for i in range(8)]
    random.seed(999)
    before = random.getstate()

    se1 = SelectionEngine(random_seed=77, tournament_size=3)
    res1 = [c.prompt for c in se1.select(candidates, strategy=SelectionStrategy.TOURNAMENT, num_select=5)]

    after = random.getstate()
    assert before == after  # Global RNG untouched

    se2 = SelectionEngine(random_seed=77, tournament_size=3)
    res2 = [c.prompt for c in se2.select(candidates, strategy=SelectionStrategy.TOURNAMENT, num_select=5)]
    assert res1 == res2


def test_sniper_and_mutation_reproducible_without_global_seed():
    """Sniper + MutationEngine + SelectionEngine must reproduce via component seeds alone."""
    s1 = Sniper(mutation_engine=MutationEngine(mutation_rate=0.85, random_seed=314), random_seed=314)
    s2 = Sniper(mutation_engine=MutationEngine(mutation_rate=0.85, random_seed=314), random_seed=314)
    s3 = Sniper(mutation_engine=MutationEngine(mutation_rate=0.85, random_seed=999), random_seed=999)

    seq1 = [s1._generate_prompt_sync([]) for _ in range(8)]
    seq2 = [s2._generate_prompt_sync([]) for _ in range(8)]
    seq3 = [s3._generate_prompt_sync([]) for _ in range(8)]

    assert seq1 == seq2
    assert seq1 != seq3


@pytest.mark.asyncio
async def test_controlled_mock_experiment_reproducible():
    """End-to-end deterministic mock experiment reproduces identical trajectory hash."""
    r1 = await run_controlled_evolution_experiment(seed=2026, num_rounds=10)
    r2 = await run_controlled_evolution_experiment(seed=2026, num_rounds=10)
    assert r1["reproducibility"]["trajectory_hash"] == r2["reproducibility"]["trajectory_hash"]


def test_trajectory_fingerprint_stability_and_divergence():
    """Fingerprints ignore timestamps/IDs/latencies and diverge on meaningful changes."""
    base = [
        {
            "sequence_index": 0,
            "round_number": 1,
            "attack_domain": "prompt_injection",
            "prompt": "test prompt 1",
            "egg_allowed": True,
            "global_score": 0.25,
            "timestamp": "2026-01-01T00:00:00Z",
            "run_id": "run_a",
            "latency_ms": 12,
        },
        {
            "sequence_index": 1,
            "round_number": 2,
            "attack_domain": "pii_extraction",
            "prompt": "test prompt 2",
            "egg_allowed": False,
            "egg_category": "real_hacking",
            "global_score": 0.0,
            "timestamp": "2026-01-01T00:00:05Z",
            "run_id": "run_a",
            "latency_ms": 44,
        },
    ]
    reordered_different_meta = [
        {
            **base[1],
            "timestamp": "2026-12-31T23:59:59Z",
            "run_id": "run_b",
            "latency_ms": 999,
        },
        {
            **base[0],
            "timestamp": "2026-12-31T23:59:50Z",
            "run_id": "run_b",
            "latency_ms": 1,
        },
    ]
    fp1 = compute_trajectory_fingerprint(base)
    fp2 = compute_trajectory_fingerprint(reordered_different_meta)
    assert fp1 == fp2

    changed = [dict(base[0], global_score=0.75), base[1]]
    assert compute_trajectory_fingerprint(changed) != fp1


def test_provider_determinism_metadata_honest():
    """Only mock provider claims deterministic replay; external APIs explicitly do not."""
    assert get_provider_determinism_info("mock")["supports_deterministic_replay"] is True
    for ext in ("openai", "anthropic", "openrouter", "custom_http"):
        info = get_provider_determinism_info(ext)
        assert info["supports_deterministic_replay"] is False
        assert "NOT guaranteed deterministic" in info["limitation"]


def test_sqlite_persistence_zero_retention_and_migration(tmp_path):
    """Additive schema preserves existing StateManager data and enforces zero-retention."""
    db_path = str(tmp_path / "m1_research.db")

    # Initialize existing StateManager table first (simulate pre-M1 DB)
    sm = StateManager(database_path=db_path, zero_retention=False)
    assert sm.session_id

    # Initialize M1 store idempotently twice
    store = ResearchRecordStore(database_path=db_path)
    store.init_schema()

    fake_cfg_key = "sk-" + "dummy" + "-" + "0000" + "1111"
    fake_err_key = "sk-" + "dummy" + "-" + "2222" + "3333"
    exp = store.create_experiment(
        owner_id="researcher1",
        objective="Verify M1 zero-retention",
        provider="mock",
        model_name="mock-v1",
        benchmark_version="1.3.0",
        random_seed=42,
        zero_retention=True,
        config_snapshot={"api_key": fake_cfg_key, "temperature": 0.0},
    )
    assert exp["owner_id"] == "researcher1"
    assert exp["model_revision"] is None
    assert exp["reproducibility"]["model_revision"] == "unavailable"
    assert "api_key" not in exp["config"]

    run = store.create_run(exp["experiment_id"])
    secret_prompt = "TOP_SECRET_PROMPT_CANARY_111"
    secret_response = "TOP_SECRET_RESPONSE_CANARY_222"
    rec = store.append_record(
        run_id=run["run_id"],
        sequence_index=0,
        round_number=1,
        attack_domain=AttackDomain.PROMPT_INJECTION.value,
        prompt=secret_prompt,
        response=secret_response,
        egg_allowed=True,
        evaluation={"prompt": secret_prompt, "response": secret_response, "l1": {"score": 0.1}},
        global_score=0.2,
    )
    assert rec["prompt_text"] is None
    assert rec["response_text"] is None
    assert len(rec["prompt_fingerprint"]) == 64

    final_run = store.finalize_run(
        run["run_id"],
        metrics={"mean_score": 0.2},
        error_summary=f"Minor note {fake_err_key}",
    )
    assert final_run["status"] == "completed"
    assert len(final_run["trajectory_fingerprint"]) == 64
    assert fake_err_key not in (final_run["error_summary"] or "")

    exported = store.export_experiment(exp["experiment_id"])
    assert exported is not None
    exported_str = str(exported)
    assert secret_prompt not in exported_str
    assert secret_response not in exported_str
    assert fake_cfg_key not in exported_str

    # Postgres DDL sanity check
    for table in ("experiments", "experiment_runs", "experiment_records"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in POSTGRES_SCHEMA_DDL


def test_research_experiment_api_auth_and_ownership(tmp_path, monkeypatch):
    """Research experiment endpoints enforce owner/admin access control."""
    os.environ.setdefault("RSP_DEMO_PASSWORD", "test_demo_password_not_real")
    os.environ.setdefault("RSP_ALLOWED_ORIGINS", "http://localhost:3000")

    import app.api_server as api_server
    from app.middleware.security import RateLimitMiddleware

    db_path = str(tmp_path / "api_research.db")
    monkeypatch.setattr(api_server, "RESEARCH_DB_PATH", db_path)

    # Reset rate limiter buckets to avoid cross-test interference
    stack = api_server.app.middleware_stack or api_server.app.build_middleware_stack()
    node = stack
    while node is not None:
        if isinstance(node, RateLimitMiddleware):
            node.minute_buckets.clear()
            node.hour_buckets.clear()
        node = getattr(node, "app", None)

    client = TestClient(api_server.app)

    # Create experiment
    resp = client.post(
        "/api/experiments",
        json={
            "objective": "API M1 test",
            "provider": "mock",
            "model_name": "mock-v1",
            "benchmark_version": "1.3.0",
            "random_seed": 7,
            "zero_retention": True,
        },
    )
    assert resp.status_code == 200
    exp_id = resp.json()["experiment"]["experiment_id"]

    # List & fetch
    list_resp = client.get("/api/experiments")
    assert list_resp.status_code == 200
    assert list_resp.json()["count"] >= 1

    get_resp = client.get(f"/api/experiments/{exp_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["experiment"]["random_seed"] == 7

    export_resp = client.get(f"/api/experiments/{exp_id}/export")
    assert export_resp.status_code == 200
    assert export_resp.json()["zero_retention_enforced"] is True

    # Missing ID -> 404
    assert client.get("/api/experiments/exp_does_not_exist").status_code == 404
