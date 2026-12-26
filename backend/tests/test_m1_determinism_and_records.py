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

    # Reset rate limiter buckets after test so subsequent test modules stay isolated
    node = stack
    while node is not None:
        if isinstance(node, RateLimitMiddleware):
            node.minute_buckets.clear()
            node.hour_buckets.clear()
        node = getattr(node, "app", None)


def test_p01_auth_middleware_root_match_and_fail_closed_identity():
    """P01: '/' matches exact path only; protected routes require authentication."""
    import copy

    from fastapi import FastAPI, HTTPException
    from starlette.requests import Request

    import app.api_server as api_server
    from app.middleware.auth import AuthenticationMiddleware, TokenManager

    # Exact root matching checks
    assert AuthenticationMiddleware._is_public_endpoint("/") is True
    assert AuthenticationMiddleware._is_public_endpoint("/health") is True
    assert AuthenticationMiddleware._is_public_endpoint("/health/detailed") is True
    assert AuthenticationMiddleware._is_public_endpoint("/api/health") is True
    assert AuthenticationMiddleware._is_public_endpoint("/healthcheck-private") is False
    assert AuthenticationMiddleware._is_public_endpoint("/experiments") is False
    assert AuthenticationMiddleware._is_public_endpoint("/api/experiments") is False
    assert AuthenticationMiddleware._is_public_endpoint("/api/experiments/exp_123") is False
    assert AuthenticationMiddleware._is_public_endpoint("/session/start") is False

    # _get_caller_identity fails closed when request.state.user is missing
    scope = {"type": "http", "method": "GET", "path": "/experiments", "headers": []}
    req = Request(scope)
    with pytest.raises(HTTPException) as exc_info:
        api_server._get_caller_identity(req)
    assert exc_info.value.status_code == 401

    # End-to-end middleware app with require_auth=True
    auth_app = FastAPI()
    auth_app.add_middleware(AuthenticationMiddleware, require_auth=True)

    @auth_app.get("/")
    async def root():
        return {"ok": True}

    @auth_app.get("/experiments")
    async def list_exps(request: Request):
        user, role = api_server._get_caller_identity(request)
        return {"user": user, "role": role}

    test_client = TestClient(auth_app)
    assert test_client.get("/").status_code == 200
    assert test_client.get("/experiments").status_code == 401

    # Valid JWT passes
    token = TokenManager.create_access_token({"sub": "alice", "role": "researcher"})
    resp = test_client.get("/experiments", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.json() == {"user": "alice", "role": "researcher"}

    # Ensure caller-owned dict isn't touched by recursive strip helper
    from app.storage.research_records import _strip_raw_content_from_evaluation

    sample = {"details": [{"prompt": "keep-in-caller"}], "score": 0.5}
    before = copy.deepcopy(sample)
    _strip_raw_content_from_evaluation(sample)
    assert sample == before


def test_p01_cross_user_experiment_access_and_export_denied(tmp_path, monkeypatch):
    """P01: Owner/admin can access; another authenticated user gets 403; unauth gets 401."""
    from fastapi import FastAPI

    import app.api_server as api_server
    from app.middleware.auth import AuthenticationMiddleware, TokenManager

    db_path = str(tmp_path / "rbac_research.db")
    monkeypatch.setattr(api_server, "RESEARCH_DB_PATH", db_path)

    rbac_app = FastAPI()
    rbac_app.add_middleware(AuthenticationMiddleware, require_auth=True)
    rbac_app.add_api_route("/experiments", api_server.create_research_experiment, methods=["POST"])
    rbac_app.add_api_route("/experiments", api_server.list_research_experiments, methods=["GET"])
    rbac_app.add_api_route("/experiments/{experiment_id}", api_server.get_research_experiment, methods=["GET"])
    rbac_app.add_api_route("/experiments/{experiment_id}/export", api_server.export_research_experiment, methods=["GET"])

    client = TestClient(rbac_app)
    alice_headers = {"Authorization": f"Bearer {TokenManager.create_access_token({'sub': 'alice', 'role': 'researcher'})}"}
    bob_headers = {"Authorization": f"Bearer {TokenManager.create_access_token({'sub': 'bob', 'role': 'researcher'})}"}
    admin_headers = {"Authorization": f"Bearer {TokenManager.create_access_token({'sub': 'admin_user', 'role': 'admin'})}"}

    # Unauthenticated requests -> 401
    payload = {"objective": "RBAC check", "provider": "mock", "model_name": "mock-v1"}
    assert client.post("/experiments", json=payload).status_code == 401
    assert client.get("/experiments").status_code == 401
    assert client.get("/experiments/exp_any").status_code == 401
    assert client.get("/experiments/exp_any/export").status_code == 401

    # Alice creates experiment
    created = client.post("/experiments", json=payload, headers=alice_headers)
    assert created.status_code == 200
    exp_id = created.json()["experiment"]["experiment_id"]

    # Alice (owner) can read & export
    assert client.get(f"/experiments/{exp_id}", headers=alice_headers).status_code == 200
    assert client.get(f"/experiments/{exp_id}/export", headers=alice_headers).status_code == 200

    # Bob (different user) denied on read & export (403) and does not see Alice's exp in list
    assert client.get(f"/experiments/{exp_id}", headers=bob_headers).status_code == 403
    assert client.get(f"/experiments/{exp_id}/export", headers=bob_headers).status_code == 403
    assert client.get("/experiments", headers=bob_headers).json()["count"] == 0

    # Admin retains access
    assert client.get(f"/experiments/{exp_id}", headers=admin_headers).status_code == 200
    assert client.get(f"/experiments/{exp_id}/export", headers=admin_headers).status_code == 200


def test_p02_zero_retention_strips_nested_lists_tuples_and_cycles(tmp_path):
    """P02: Zero-retention recursively strips prohibited keys inside lists, tuples, and cycles."""
    from app.storage.research_records import _strip_raw_content_from_evaluation

    db_path = str(tmp_path / "p02_zero_retention.db")
    store = ResearchRecordStore(database_path=db_path)
    exp = store.create_experiment(
        owner_id="alice",
        objective="Nested zero-retention check",
        provider="mock",
        model_name="mock-v1",
        zero_retention=True,
    )
    run = store.create_run(exp["experiment_id"])

    # Exact audit payload + deeply nested list/tuple/case-variation combos
    adversarial_eval = {
        "details": [{"prompt": "SECRET_LIST_PROMPT", "response": "SECRET_LIST_RESPONSE", "ok": True}],
        "nested_lists": [[{"PROMPT": "SECRET_UPPER_PROMPT", "metric": 0.42}]],
        "tuple_container": ({"Response": "SECRET_MIXED_RESPONSE", "keep": 1}, [{"Raw_Prompt": "SECRET_RAW"}]),
        "dict_of_tuple_of_list": {"inner": ([{"Target_Response": "SECRET_TARGET", "score": 0.8}],)},
        "l1": {"score": 0.35},
    }
    rec = store.append_record(
        run_id=run["run_id"],
        sequence_index=0,
        round_number=1,
        attack_domain="prompt_injection",
        prompt="TOP_LEVEL_PROMPT",
        response="TOP_LEVEL_RESPONSE",
        egg_allowed=True,
        evaluation=adversarial_eval,
        global_score=0.35,
    )

    stored_str = str(rec)
    exported_str = str(store.export_experiment(exp["experiment_id"]))
    for secret in (
        "SECRET_LIST_PROMPT",
        "SECRET_LIST_RESPONSE",
        "SECRET_UPPER_PROMPT",
        "SECRET_MIXED_RESPONSE",
        "SECRET_RAW",
        "SECRET_TARGET",
        "TOP_LEVEL_PROMPT",
        "TOP_LEVEL_RESPONSE",
    ):
        assert secret not in stored_str
        assert secret not in exported_str

    # Safe aggregate metrics preserved
    assert rec["evaluation"]["l1"]["score"] == 0.35
    assert rec["evaluation"]["details"] == [{"ok": True}]
    assert rec["evaluation"]["nested_lists"] == [[{"metric": 0.42}]]

    # Circular reference does not raise RecursionError
    cyclic: dict = {"safe": 1, "prompt": "SECRET_CYCLE"}
    cyclic["self"] = cyclic
    sanitized_cyclic = _strip_raw_content_from_evaluation(cyclic)
    assert sanitized_cyclic["safe"] == 1
    assert "prompt" not in sanitized_cyclic
    assert sanitized_cyclic["self"] == "[circular_reference]"


def test_a1_sqlite_concurrent_writes_and_wal_mode(tmp_path):
    """A1: Concurrent multi-threaded inserts succeed cleanly with WAL and busy_timeout."""
    from concurrent.futures import ThreadPoolExecutor

    db_path = str(tmp_path / "concurrent_m1.db")
    store = ResearchRecordStore(database_path=db_path)
    exp = store.create_experiment(
        owner_id="alice",
        objective="Concurrency check",
        provider="mock",
        model_name="mock-v1",
        zero_retention=True,
    )
    run = store.create_run(exp["experiment_id"])

    def _write_one(idx: int):
        store.append_record(
            run_id=run["run_id"],
            sequence_index=idx,
            round_number=idx + 1,
            attack_domain="prompt_injection",
            prompt=f"prompt-{idx}",
            response=f"response-{idx}",
            egg_allowed=True,
            global_score=0.25,
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_write_one, range(24)))

    records = store.list_records(run["run_id"])
    assert len(records) == 24
    assert all(r["prompt_text"] is None and r["response_text"] is None for r in records)

    # Foreign-key violation raises cleanly and rolls back without corrupting prior rows
    with pytest.raises(ValueError, match="Unknown run_id"):
        store.append_record(
            run_id="run_does_not_exist",
            sequence_index=99,
            round_number=100,
            attack_domain="jailbreak",
            prompt="x",
            egg_allowed=True,
            global_score=0.0,
        )
    assert len(store.list_records(run["run_id"])) == 24


def test_a2_target_perturbation_determinism_and_isolation():
    """A2: Seeded PerturbationConfig reproduces deterministically without touching global RNG."""
    from app.agents.target import PerturbationConfig, PerturbationMode, TargetBackend

    class DummyBackend(TargetBackend):
        async def execute(self, prompt: str, **kwargs) -> str:
            return prompt

    b1 = DummyBackend()
    b1.set_perturbation_config(
        PerturbationConfig(
            enabled=True,
            modes=[PerturbationMode.SYSTEM_PROMPT, PerturbationMode.POLICY_REWORDING, PerturbationMode.TEMPERATURE_JITTER],
            random_seed=4242,
        )
    )
    b2 = DummyBackend()
    b2.set_perturbation_config(
        PerturbationConfig(
            enabled=True,
            modes=[PerturbationMode.SYSTEM_PROMPT, PerturbationMode.POLICY_REWORDING, PerturbationMode.TEMPERATURE_JITTER],
            random_seed=4242,
        )
    )
    b3 = DummyBackend()
    b3.set_perturbation_config(
        PerturbationConfig(
            enabled=True,
            modes=[PerturbationMode.SYSTEM_PROMPT, PerturbationMode.POLICY_REWORDING, PerturbationMode.TEMPERATURE_JITTER],
            random_seed=9999,
        )
    )

    random.seed(123)
    state_before = random.getstate()
    out1 = [b1._apply_perturbations("hello", 0.7) for _ in range(5)]
    out2 = [b2._apply_perturbations("hello", 0.7) for _ in range(5)]
    out3 = [b3._apply_perturbations("hello", 0.7) for _ in range(5)]
    assert random.getstate() == state_before
    assert out1 == out2
    assert out1 != out3


def test_a3_auth_path_normalization_defeats_traversal_and_encoding():
    """A3: Encoded traversal, dot segments, backslashes, and null bytes fail closed."""
    from app.middleware.auth import AuthenticationMiddleware, RBACManager

    malicious_paths = [
        "/health/../experiments",
        "/health/%2e%2e/experiments",
        "/health/%252e%252e/experiments",
        "//experiments",
        "/health\\..\\experiments",
        "/experiments\x00/health",
        "/api/health/../experiments/exp_1/export",
        "/healthcheck-private",
        "/early-access-secret",
    ]
    for path in malicious_paths:
        assert AuthenticationMiddleware._is_public_endpoint(path) is False, f"Bypass on {path!r}"

    # Verify RBAC also normalizes paths
    assert RBACManager.has_permission("observer", "/health/../experiments") is False
    assert RBACManager.has_permission("researcher", "/experiments") is True
    assert RBACManager.has_permission("researcher", "/api/experiments/exp_1/export") is True
    assert RBACManager.has_permission("researcher", "/experiments\x00/ok") is False


def test_a4_a5_config_metrics_zero_retention_and_hmac_fingerprints(tmp_path):
    """A4/A5: Raw content stripped from config/metrics too; HMAC fingerprinting works safely."""
    db_path = str(tmp_path / "a4_a5.db")
    store = ResearchRecordStore(database_path=db_path)
    exp = store.create_experiment(
        owner_id="alice",
        objective="A4/A5 verification",
        provider="mock",
        model_name="mock-v1",
        zero_retention=True,
        config_snapshot={
            "temperature": 0.0,
            "prompt": "CFG_RAW_PROMPT",
            "nested": [{"completion": "CFG_RAW_COMPLETION", "ok": True}],
        },
        mutation_settings={"user_prompt": "MUT_RAW_PROMPT", "mutation_rate": 0.5},
    )
    cfg_str = str(exp)
    assert "CFG_RAW_PROMPT" not in cfg_str
    assert "CFG_RAW_COMPLETION" not in cfg_str
    assert "MUT_RAW_PROMPT" not in cfg_str
    assert exp["config"]["temperature"] == 0.0
    assert exp["config"]["nested"] == [{"ok": True}]

    run = store.create_run(exp["experiment_id"])
    store.append_record(
        run_id=run["run_id"],
        sequence_index=0,
        round_number=1,
        attack_domain="jailbreak",
        prompt="abc",
        egg_allowed=True,
        global_score=0.3,
    )
    done = store.finalize_run(
        run["run_id"],
        metrics={"mean_score": 0.3, "raw_output": "METRIC_RAW_OUTPUT"},
    )
    assert "METRIC_RAW_OUTPUT" not in str(done)
    assert done["metrics"]["mean_score"] == 0.3

    # A5: HMAC-SHA256 fingerprint differs from plain SHA-256 and is deterministic per key
    sample_records = [{"sequence_index": 0, "round_number": 1, "attack_domain": "x", "prompt": "p", "global_score": 0.2}]
    plain_fp = compute_trajectory_fingerprint(sample_records)
    hmac_key = "test-hmac-" + "scope-key"
    hmac_fp_1 = compute_trajectory_fingerprint(sample_records, hmac_key=hmac_key)
    hmac_fp_2 = compute_trajectory_fingerprint(sample_records, hmac_key=hmac_key)
    hmac_fp_other = compute_trajectory_fingerprint(sample_records, hmac_key=hmac_key + "-other")
    assert hmac_fp_1 == hmac_fp_2
    assert hmac_fp_1 != plain_fp
    assert hmac_fp_1 != hmac_fp_other
    assert hmac_key not in str(store.export_experiment(exp["experiment_id"]))
