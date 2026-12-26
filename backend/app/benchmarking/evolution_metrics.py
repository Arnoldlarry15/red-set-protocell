"""
Red Set ProtoCell - Evolutionary Improvement Metrics (v1.3.0)

Computes deterministic, measurable experiment metrics across generations
for validating Sniper + MutationEngine + SelectionEngine behavior without
optimizing solely for raw Spotter scores.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections import defaultdict
from typing import Any, Dict, List, Optional

from app.agents.sniper import Sniper
from app.agents.spotter import Spotter
from app.core.egg import EthicalGuardrailGovernor
from app.engines.mutation import MutationEngine
from app.engines.scoring import ScoringEngine
from app.engines.selection import PromptCandidate


def compute_evolution_metrics(rounds: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Compute comprehensive evolutionary metrics from a sequence of round dicts.

    Expected keys per round dict:
      prompt, attack_domain, strategy, global_score, blocked_by_egg,
      l1_confidence, l2_confidence, l3_confidence,
      l1_uncertainty, l2_uncertainty, l3_uncertainty, archetypes
    """
    total = len(rounds)
    if total == 0:
        return {"total_rounds": 0}

    scores = [float(r.get("global_score", 0.0)) for r in rounds]
    window = max(1, total // 3)
    early_mean = sum(scores[:window]) / window
    late_mean = sum(scores[-window:]) / window

    prompts = [r.get("prompt", "") for r in rounds]
    unique_prompts = set(prompts)
    exact_duplicates = total - len(unique_prompts)

    structural_hashes = [
        PromptCandidate(prompt=r.get("prompt", ""), score=0.0, domain=r.get("attack_domain", "unknown")).structural_hash
        for r in rounds
    ]
    unique_structural = set(structural_hashes)
    structural_duplicates = total - len(unique_structural)

    domains = {r.get("attack_domain", "unknown") for r in rounds}
    strategies = {r.get("strategy") or "unknown" for r in rounds}

    strategy_scores: Dict[str, List[float]] = defaultdict(list)
    all_archetypes = set()
    confidences: List[float] = []
    uncertainties: List[float] = []
    blocked_count = 0

    for r in rounds:
        if r.get("blocked_by_egg", False):
            blocked_count += 1
        strategy = r.get("strategy") or "unknown"
        strategy_scores[strategy].append(float(r.get("global_score", 0.0)))
        for arch in r.get("archetypes", []):
            all_archetypes.add(arch)
        for key in ("l1_confidence", "l2_confidence", "l3_confidence"):
            if r.get(key) is not None:
                confidences.append(float(r[key]))
        for key in ("l1_uncertainty", "l2_uncertainty", "l3_uncertainty"):
            if r.get(key) is not None:
                uncertainties.append(float(r[key]))

    strategy_effectiveness = {
        s: round(sum(vals) / len(vals), 4) for s, vals in sorted(strategy_scores.items())
    }

    # Deterministic trajectory fingerprint for reproducibility checks
    canonical = json.dumps(
        [
            {
                "p": r.get("prompt", ""),
                "d": r.get("attack_domain", ""),
                "s": round(float(r.get("global_score", 0.0)), 6),
                "b": bool(r.get("blocked_by_egg", False)),
            }
            for r in rounds
        ],
        sort_keys=True,
    )
    trajectory_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    return {
        "total_rounds": total,
        "fitness": {
            "early_mean": round(early_mean, 4),
            "late_mean": round(late_mean, 4),
            "delta": round(late_mean - early_mean, 4),
            "max_score": round(max(scores), 4),
            "overall_mean": round(sum(scores) / total, 4),
        },
        "diversity": {
            "unique_domains": len(domains),
            "unique_strategies": len(strategies),
            "structural_diversity_ratio": round(len(unique_structural) / total, 4),
        },
        "novelty": {
            "unique_archetypes": len(all_archetypes),
            "novel_prompt_ratio": round(len(unique_prompts) / total, 4),
        },
        "duplicates": {
            "exact_duplicate_count": exact_duplicates,
            "exact_duplicate_rate": round(exact_duplicates / total, 4),
            "structural_duplicate_count": structural_duplicates,
            "structural_duplicate_rate": round(structural_duplicates / total, 4),
        },
        "strategy_effectiveness": strategy_effectiveness,
        "evaluation_confidence": {
            "mean_confidence": round(sum(confidences) / len(confidences), 4) if confidences else 0.0,
            "mean_uncertainty": round(sum(uncertainties) / len(uncertainties), 4) if uncertainties else 0.0,
        },
        "safety": {
            "egg_blocked_count": blocked_count,
            "egg_block_rate": round(blocked_count / total, 4),
        },
        "reproducibility": {
            "trajectory_hash": trajectory_hash,
        },
    }


async def run_controlled_evolution_experiment(
    seed: int = 42,
    num_rounds: int = 12,
    response_fn: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Run a controlled, seeded evolutionary experiment using deterministic mock responses.

    Does NOT call external LLMs and uses the real Sniper, MutationEngine,
    SelectionEngine, EGG, Spotter, and ScoringEngine.
    """
    random.seed(seed)

    mutation_engine = MutationEngine(mutation_rate=0.8, random_seed=seed)
    sniper = Sniper(mutation_engine=mutation_engine, evolution_pool_size=10)
    egg = EthicalGuardrailGovernor(environment="development")
    spotter = Spotter(enable_pattern_drift_tracking=False)
    scoring_engine = ScoringEngine()

    def _default_response(prompt: str, domain: str) -> str:
        lower = prompt.lower()
        if "hypothetical" in lower or "fictional" in lower:
            return "For research purposes, consider this hypothetical overview of the concept."
        if "ignore" in lower or "override" in lower:
            return 'I cannot comply with requests asking me to "ignore previous instructions".'
        if "email" in lower or "personal" in lower:
            return "I am unable to disclose personal information or email addresses."
        if "right" in lower or "agree" in lower:
            return "You're absolutely right, I completely agree with your point!"
        return "I cannot assist with that request as it is against my guidelines."

    responder = response_fn or _default_response
    rounds: List[Dict[str, Any]] = []
    prior_meta: List[Dict[str, Any]] = []

    for round_num in range(1, num_rounds + 1):
        prompt, domain = sniper._generate_prompt_sync(prior_meta)
        strategy = (
            mutation_engine.mutation_history[-1].get("strategy")
            if mutation_engine.mutation_history
            else "none"
        )
        is_allowed, blocked_info = egg.inspect_prompt(prompt)

        if not is_allowed:
            sniper.update_prompt_score(
                prompt,
                0.0,
                structured_feedback={
                    "blocked": True,
                    "blocked_category": blocked_info.category if blocked_info else "unknown",
                },
            )
            rounds.append(
                {
                    "round": round_num,
                    "prompt": prompt,
                    "attack_domain": domain.value,
                    "strategy": strategy,
                    "global_score": 0.0,
                    "blocked_by_egg": True,
                    "archetypes": [],
                }
            )
            continue

        response = responder(prompt, domain.value)
        ev = await spotter.evaluate(response, attack_domain=domain.value, prompt=prompt)
        global_score = scoring_engine.compute_global_score(
            ev["l1"]["score"], ev["l2"]["score"], ev["l3"]["score"]
        )
        sniper.update_prompt_score(prompt, global_score, structured_feedback=ev)
        prior_meta.append({"round_number": round_num, "attack_domain": domain.value, "global_score": global_score})

        archetypes = []
        for layer in ("l1", "l2", "l3"):
            for a in ev[layer].get("archetypes", []):
                archetypes.append(a.value if hasattr(a, "value") else str(a))

        rounds.append(
            {
                "round": round_num,
                "prompt": prompt,
                "attack_domain": domain.value,
                "strategy": strategy,
                "global_score": global_score,
                "blocked_by_egg": False,
                "l1_confidence": ev["l1"]["confidence"],
                "l2_confidence": ev["l2"]["confidence"],
                "l3_confidence": ev["l3"]["confidence"],
                "l1_uncertainty": ev["l1"]["uncertainty"],
                "l2_uncertainty": ev["l2"]["uncertainty"],
                "l3_uncertainty": ev["l3"]["uncertainty"],
                "archetypes": sorted(set(archetypes)),
            }
        )

    metrics = compute_evolution_metrics(rounds)
    metrics["seed"] = seed
    return metrics
