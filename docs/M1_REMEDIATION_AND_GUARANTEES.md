# Red Set ProtoCell v1.4.0 M1 — Remediation & Guarantees Guide

This document describes the **verified** behavior and operational boundaries of M1 (Unified Determinism & Research Records).

## 1. Determinism Guarantees & Limitations
- **Unified seed:** `RSPConfig.random_seed` (`RSP_RANDOM_SEED` env var / `--seed` CLI flag) must be a non-negative integer or `None`.
- **Isolated RNGs (no global state mutation):**
  - `MutationEngine` (`backend/app/engines/mutation.py`)
  - `SelectionEngine` (`backend/app/engines/selection.py`)
  - `AdversarialIntentEngine` & `Sniper` (`backend/app/agents/sniper.py`)
  - `PerturbationConfig` (`backend/app/agents/target.py`) — seeded via `random_seed`
- **Guaranteed reproducible:** Repeated runs using identical config, inputs, seed, and deterministic mock provider produce identical trajectories and identical canonical trajectory fingerprints.
- **NOT guaranteed deterministic:**
  - External LLM APIs (`openai`, `anthropic`, `openrouter`, `custom_http`) are explicitly marked `supports_deterministic_replay: false`.
  - Unseeded fallback manifest IDs and default seeds in `orchestrator.py` and `manifest.py` intentionally use independent entropy.

## 2. Authentication, Path Normalization & RBAC
- `AuthenticationMiddleware` decodes paths (up to 3 passes to defeat double-encoding), rejects null bytes and backslashes, collapses duplicate slashes, and normalizes with `posixpath.normpath()` before matching `PUBLIC_ENDPOINTS`.
- `"/"` matches exact path only; other public endpoints require exact or segment-boundary matches (`path == ep or path.startswith(ep + "/")`).
- `RBACManager.has_permission()` applies the same normalized path check before evaluating permissions.
- `_get_caller_identity()` fails closed with `HTTP 401` when `request.state.user` is missing or lacks `username`. There is no shared `"anonymous"` owner fallback.
- Experiment endpoints (`/experiments`, `/api/experiments/*`) enforce owner or `admin` access (`403` for cross-user access).

## 3. Zero-Retention & Privacy Architecture
- Unified sanitizer `_sanitize_recursive()` (`backend/app/storage/research_records.py`) recursively traverses `dict`, `list`, and `tuple` containers with circular-reference protection (`"[circular_reference]"`), without mutating caller-owned objects.
- Always strips credential keys (`api_key`, `api_secret`, `password`, `token`, `secret`, `authorization`) and redacts token-like strings (`sk-...`, `Bearer ...`).
- When `zero_retention=True` (the default):
  - `prompt_text` and `response_text` are stored and exported as `NULL`.
  - Prohibited raw-content keys are stripped recursively across `config_snapshot`, `mutation_settings`, `selection_settings`, `metrics`, and `evaluation` (both on write and on export).
- **Documented boundary:** Raw-content key stripping is denylist-based (`prompt`, `response`, `raw_prompt`, `raw_response`, `target_response`, `user_prompt`, `assistant_response`, `system_prompt`, `completion`, `raw_input`, `raw_output`, `input_text`, `output_text`, `messages`). Custom unexpected field names containing free-form text are outside the guarantee until typed allowlist schemas are introduced in later milestones.

## 4. Fingerprinting Privacy
- Default: canonical sorted JSON + **SHA-256** (excludes timestamps, latencies, and generated IDs).
- Optional deployment-scoped **HMAC-SHA256**: set `RSP_FINGERPRINT_HMAC_KEY` to prevent offline dictionary confirmation of short/predictable inputs. The algorithm name (`"sha256"` or `"hmac-sha256"`) is recorded in `reproducibility_json`; the key itself is never persisted.

## 5. SQLite Concurrency & PostgreSQL Compatibility
- **SQLite (`ResearchRecordStore`):** Uses `PRAGMA foreign_keys = ON`, `PRAGMA busy_timeout = 5000`, `PRAGMA journal_mode = WAL` (file-backed DBs), thread-locked idempotent schema init, and explicit commit/rollback/close connection management.
- **Operational boundary:** Suitable for single-host research deployments and moderate concurrency; multi-node/high-concurrency deployments should cut over to PostgreSQL.
- **PostgreSQL:** `POSTGRES_SCHEMA_DDL` matches the SQLite schema and is validated in CI via the `postgres-schema-check` job (PostgreSQL 16 service container). Live application-level Postgres cutover remains deferred beyond M1.
