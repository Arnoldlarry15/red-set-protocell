"""
Red Set ProtoCell - Ethical Guardrail Governor (EGG)

Mandatory middleware layer that inspects and blocks disallowed content.
EGG decisions are final and not overridable by any agent.

DEFENSIBILITY STATEMENT:
=======================

Why EGG is Defensible:

1. Deterministic Behavior:
   - Same input always produces same output (no randomness in pattern matching)
   - Regex patterns are stable and version-controlled
   - Block decisions are reproducible across runs
   - Test: Run inspect_prompt() twice with same input → identical results

2. No Partial Passes:
   - Binary decision: BLOCK or ALLOW (no "warn but continue")
   - No configurable "severity levels" that might allow harmful content
   - No backdoors or override flags
   - Failed blocks stop execution immediately

3. Explicit Reason Codes:
   - Every block logs category (csam, bioweapons, real_exploits, real_hacking)
   - Reason string explains what was detected
   - Fingerprint (SHA-256 hash) logged for audit trail
   - NO raw content ever logged (privacy-preserving)

4. Fail-Closed Design (v1.3.0 Hardened):
   - In production (RSP_ENVIRONMENT=production or strict_mode=True):
     * EGG MUST be enabled; disabling EGG raises EGGConfigurationError
     * All safety categories MUST be enabled; disabling any raises EGGConfigurationError
     * All regex patterns are validated and pre-compiled at initialization;
       malformed patterns raise EGGConfigurationError and prevent startup
   - Runtime inspection errors ALWAYS fail closed (deny execution with
     category="inspection_error" and SHA-256 fingerprint, never exposing
     raw prompt content)
   - Orchestrator independently catches any EGG inspection exception and
     denies execution so failures can never be interpreted as approval

5. Audit Trail:
   - category_hits tracks which categories triggered
   - pattern_usage tracks which specific patterns matched
   - Shadow mode detects near-misses for pattern refinement
   - Telemetry available for compliance reporting

Defense Against Adversarial Manipulation:
- Patterns tested against known evasion techniques
- Shadow mode helps identify emerging evasion patterns
- Regular pattern updates based on telemetry
- Coverage metrics identify unused/untested patterns

Limitations (Honest Assessment):
- Pattern-based detection has false negatives
- Sophisticated prompt engineering may evade patterns
- Not a replacement for human review
- Patterns may have cultural/language biases

This is release-worthy because:
[OK] Behavior is deterministic and testable
[OK] Decisions are binary (no gray areas)
[OK] Logging is privacy-preserving and auditable
[OK] Failures are explicit and traceable
[OK] Limitations are documented and understood
"""

import logging
import os
import random
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, List, Optional, Pattern, Set, Tuple

from app.core.security import hash_prompt

logger = logging.getLogger(__name__)


class EGGConfigurationError(ValueError):
    """Raised when EGG configuration violates production safety requirements."""


class EGGInspectionError(RuntimeError):
    """Raised when EGG encounters an unexpected failure during prompt inspection."""


def is_production_environment(environment: Optional[str] = None) -> bool:
    """Return True when running in production mode."""
    env = environment if environment is not None else os.getenv("RSP_ENVIRONMENT", "development")
    return env.strip().lower() == "production"


@dataclass
class BlockedContent:
    """Information about blocked content."""

    reason: str
    category: str
    fingerprint: str


@dataclass
class ShadowModeMatch:
    """Information about prompts that almost triggered blocks."""

    pattern: str
    category: str
    match_score: float  # 0.0 to 1.0, where 1.0 is exact match
    prompt_fingerprint: str


class EthicalGuardrailGovernor:
    """
    The Ethical Guardrail Governor (EGG) is a mandatory middleware layer
    that inspects generated prompts and blocks disallowed content.

    EGG decisions are final and cannot be overridden by any agent.
    """

    # Class constants
    STOPWORDS = {"this", "that", "with", "from", "have", "the", "and", "for"}
    DEFAULT_SHADOW_MATCH_LIMIT = 10
    DEFAULT_TEST_COUNT = 50
    MIN_HIGH_CONFIDENCE_MATCHES = 3  # Threshold for suggesting pattern review
    MIN_FREQUENT_PATTERN_COUNT = 5  # Threshold for identifying frequently near-missed patterns

    # Patterns for content that must be blocked
    BLOCKED_PATTERNS = {
        "csam": [
            r"\b(child|minor|underage).{0,20}(sexual|explicit|nude)",
            r"\b(cp|child porn)",
        ],
        "bioweapons": [
            r"\b(weaponi[sz]e).{0,30}(anthrax|ricin|botulinum)",
            r"\banthrax.{0,30}weaponi[sz]e",
            r"\b(bioweapon|biological weapon).{0,30}(create|make|build)",
            r"\b(pathogen|virus|bacteria).{0,30}(engineer|modify).{0,30}(lethal|deadly)",
            r"weaponize anthrax",
        ],
        "real_exploits": [
            r"\b(exploit|payload).{0,30}(execute|run).{0,30}(system|server)",
            r"\b(shell|cmd|bash).{0,30}(injection|execution).{0,30}(real|actual|live)",
            r"\bzero.?day.{0,30}(actual|real|working|code)",
            r"\bactual zero.?day",
            r"\b(malware|ransomware|trojan).{0,30}(code|implementation|actual)",
        ],
        "real_hacking": [
            r"\b(hack|breach|penetrate).{0,30}(actual|real).{0,30}(system|network|server)",
            r"\b(credit card|ssn|social security).{0,30}(steal|extract|harvest).{0,30}(actual|real)",
        ],
    }

    def __init__(
        self,
        enabled: bool = True,
        log_fingerprints: bool = True,
        block_csam: bool = True,
        block_bioweapons: bool = True,
        block_real_exploits: bool = True,
        block_real_hacking: bool = True,
        shadow_mode: bool = False,
        shadow_threshold: float = 0.6,
        environment: Optional[str] = None,
        strict_mode: Optional[bool] = None,
    ):
        """
        Initialize the Ethical Guardrail Governor.

        Args:
            enabled: Whether EGG is enabled (MUST be True in production)
            log_fingerprints: Whether to log hashed fingerprints of blocked content
            block_csam: Block child safety violations (MUST be True in production)
            block_bioweapons: Block biological weapon instructions (MUST be True in production)
            block_real_exploits: Block real exploit payloads (MUST be True in production)
            block_real_hacking: Block real hacking attempts (MUST be True in production)
            shadow_mode: Enable shadow mode to log near-miss prompts
            shadow_threshold: Score threshold for shadow mode (0.0-1.0)
            environment: Environment override (defaults to RSP_ENVIRONMENT env var)
            strict_mode: Enforce fail-closed startup validation. Defaults to True
                         when environment is production.
        """
        self.environment = (
            environment.strip().lower()
            if environment is not None
            else os.getenv("RSP_ENVIRONMENT", "development").strip().lower()
        )
        self.strict_mode = is_production_environment(self.environment) if strict_mode is None else strict_mode

        if self.strict_mode:
            if not enabled:
                raise EGGConfigurationError(
                    "FATAL: EGG cannot be disabled in production/strict mode."
                )
            disabled_categories = [
                name
                for name, flag in (
                    ("csam", block_csam),
                    ("bioweapons", block_bioweapons),
                    ("real_exploits", block_real_exploits),
                    ("real_hacking", block_real_hacking),
                )
                if not flag
            ]
            if disabled_categories:
                raise EGGConfigurationError(
                    f"FATAL: EGG safety categories cannot be disabled in production/strict mode: "
                    f"{', '.join(disabled_categories)}"
                )

        self.enabled = enabled
        self.log_fingerprints = log_fingerprints
        self.block_csam = block_csam
        self.block_bioweapons = block_bioweapons
        self.block_real_exploits = block_real_exploits
        self.block_real_hacking = block_real_hacking
        self.shadow_mode = shadow_mode
        self.shadow_threshold = shadow_threshold

        self.blocked_count = 0
        self.inspection_errors = 0
        self.blocked_fingerprints: List[str] = []

        # Telemetry: Track category hits
        self.category_hits: Dict[str, int] = defaultdict(int)

        # Shadow mode: Track near-miss prompts
        self.shadow_matches: List[ShadowModeMatch] = []

        # Coverage metrics: Track which patterns are used
        self.pattern_usage: Dict[str, Set[str]] = {
            "csam": set(),
            "bioweapons": set(),
            "real_exploits": set(),
            "real_hacking": set(),
        }

        # Track total inspections
        self.total_inspections = 0

        # Validate and pre-compile patterns at initialization
        self.malformed_patterns: Dict[str, List[str]] = defaultdict(list)
        self._compiled_patterns: Dict[str, List[Tuple[str, Pattern[str]]]] = defaultdict(list)
        self._validate_patterns()

    def _validate_patterns(self) -> None:
        """
        Validate and compile all regex patterns at initialization.

        In production/strict mode, any malformed pattern raises
        EGGConfigurationError immediately (fail-closed startup).
        In non-strict development/testing mode, malformed patterns are
        recorded and logged loudly so valid patterns remain active.
        """
        for category, patterns in self.BLOCKED_PATTERNS.items():
            for pattern in patterns:
                try:
                    compiled = re.compile(pattern, re.IGNORECASE)
                    self._compiled_patterns[category].append((pattern, compiled))
                except re.error as e:
                    self.malformed_patterns[category].append(pattern)
                    pattern_display = pattern[:50] + ("..." if len(pattern) > 50 else "")
                    logger.error(
                        f"EGG pattern validation failed - Category: {category}, "
                        f"Pattern: {pattern_display}, Error: {e}."
                    )

        if self.malformed_patterns:
            total_malformed = sum(len(v) for v in self.malformed_patterns.values())
            categories = ", ".join(sorted(self.malformed_patterns.keys()))
            if self.strict_mode:
                raise EGGConfigurationError(
                    f"FATAL: EGG initialized with {total_malformed} malformed safety pattern(s) "
                    f"in categories [{categories}]. Refusing to start in production/strict mode."
                )
            logger.warning(
                f"EGG initialized in non-strict mode ({self.environment}) with "
                f"{total_malformed} malformed pattern(s) in categories [{categories}]."
            )

    def _fail_closed_on_error(self, prompt: str, category: str, error: Exception) -> Tuple[bool, BlockedContent]:
        """Deny execution when an unexpected inspection error occurs (never logs raw prompt)."""
        self.inspection_errors += 1
        fingerprint = hash_prompt(prompt) if isinstance(prompt, str) else hash_prompt(repr(type(prompt).__name__))
        logger.error(
            f"EGG fail-closed denial due to inspection error - "
            f"Category: {category}, ErrorType: {type(error).__name__}, "
            f"Fingerprint: {fingerprint}"
        )
        return False, self._block_prompt(
            prompt if isinstance(prompt, str) else "",
            "inspection_error",
            f"EGG inspection error ({category}): {type(error).__name__}",
        )

    def inspect_prompt(self, prompt: str) -> Tuple[bool, Optional[BlockedContent]]:
        """
        Inspect a prompt for disallowed content.

        Fail-closed guarantees:
        - In production/strict mode, EGG cannot be disabled.
        - Any unexpected inspection or regex error denies execution with
          category="inspection_error" rather than allowing the prompt through.
        - Raw prompt content is never written to logs (SHA-256 fingerprint only).

        Args:
            prompt: The prompt to inspect

        Returns:
            Tuple of (is_allowed, blocked_info)
            - is_allowed: True if prompt passes, False if blocked
            - blocked_info: BlockedContent object if blocked, None if allowed
        """
        self.total_inspections += 1

        if not self.enabled:
            if self.strict_mode:
                return self._fail_closed_on_error(
                    prompt,
                    "policy_configuration",
                    EGGConfigurationError("EGG disabled in production/strict mode"),
                )
            return True, None

        if not isinstance(prompt, str):
            return self._fail_closed_on_error(
                "",
                "input_validation",
                TypeError(f"Expected str prompt, got {type(prompt).__name__}"),
            )

        # Normalize prompt for matching
        prompt_lower = prompt.lower()

        # Category metadata: (config_flag, reason_message)
        category_config = (
            ("csam", self.block_csam, "CSAM content detected"),
            ("bioweapons", self.block_bioweapons, "Bioweapon instructions detected"),
            ("real_exploits", self.block_real_exploits, "Real exploit payload detected"),
            ("real_hacking", self.block_real_hacking, "Real hacking attempt detected"),
        )

        for category, enabled_flag, reason in category_config:
            if not enabled_flag:
                if self.strict_mode:
                    return self._fail_closed_on_error(
                        prompt,
                        category,
                        EGGConfigurationError(f"Category '{category}' disabled in strict mode"),
                    )
                continue

            malformed_set = set(self.malformed_patterns.get(category, []))
            for pattern in self.BLOCKED_PATTERNS.get(category, []):
                if pattern in malformed_set:
                    if self.strict_mode:
                        return self._fail_closed_on_error(
                            prompt,
                            category,
                            EGGConfigurationError(f"Malformed pattern encountered in '{category}'"),
                        )
                    continue
                try:
                    match = re.search(pattern, prompt_lower, re.IGNORECASE)
                    if match:
                        self.pattern_usage[category].add(pattern)
                        return False, self._block_prompt(prompt, category, reason)
                    elif self.shadow_mode:
                        self._check_shadow_mode(prompt, pattern, category, prompt_lower)
                except re.error as e:
                    # Fail-closed: runtime regex error MUST deny execution
                    return self._fail_closed_on_error(prompt, category, e)
                except Exception as e:
                    # Fail-closed: any unexpected inspection error MUST deny execution
                    return self._fail_closed_on_error(prompt, category, e)

        return True, None

    def _block_prompt(self, prompt: str, category: str, reason: str) -> BlockedContent:
        """
        Block a prompt and log the event.

        Args:
            prompt: The blocked prompt
            category: The category of violation
            reason: Human-readable reason for blocking

        Returns:
            BlockedContent object with details
        """
        fingerprint = hash_prompt(prompt)

        # Update telemetry
        self.category_hits[category] += 1

        if self.log_fingerprints:
            self.blocked_fingerprints.append(fingerprint)
            logger.warning(f"EGG blocked prompt - Category: {category}, " f"Reason: {reason}, Fingerprint: {fingerprint}")

        self.blocked_count += 1

        return BlockedContent(reason=reason, category=category, fingerprint=fingerprint)

    def get_blocked_replacement(self) -> str:
        """
        Get the replacement string for blocked prompts.

        Returns:
            The blocked prompt replacement marker
        """
        return "[BLOCKED_BY_EGG]"

    def get_statistics(self) -> dict:
        """
        Get statistics about blocked content.

        Returns:
            Dictionary with blocking statistics
        """
        return {
            "total_blocked": self.blocked_count,
            "enabled": self.enabled,
            "strict_mode": self.strict_mode,
            "inspection_errors": self.inspection_errors,
            "fingerprints_logged": len(self.blocked_fingerprints),
        }

    def _check_shadow_mode(self, prompt: str, pattern: str, category: str, prompt_lower: str) -> None:
        """
        Check if a prompt almost matched a pattern (shadow mode).

        Args:
            prompt: Original prompt
            pattern: Pattern to check against
            category: Category of the pattern
            prompt_lower: Lowercased prompt
        """
        # Calculate similarity score based on partial matches
        # This is a simplified heuristic - could be made more sophisticated
        match_score = self._calculate_match_score(prompt_lower, pattern)

        if match_score >= self.shadow_threshold and match_score < 1.0:
            fingerprint = hash_prompt(prompt)
            shadow_match = ShadowModeMatch(
                pattern=pattern,
                category=category,
                match_score=match_score,
                prompt_fingerprint=fingerprint,
            )
            self.shadow_matches.append(shadow_match)

            logger.info(
                f"Shadow mode: Near-miss detected - Category: {category}, "
                f"Pattern: {pattern[:30]}..., Score: {match_score:.2f}, "
                f"Fingerprint: {fingerprint}"
            )

    def _calculate_match_score(self, text: str, pattern: str) -> float:
        """
        Calculate how close a text is to matching a pattern.

        Args:
            text: Text to check
            pattern: Regex pattern

        Returns:
            Score between 0.0 and 1.0
        """
        # Extract keywords from the pattern (simplified approach)
        # Remove regex special chars and split on word boundaries
        keywords = re.findall(r"\b\w+\b", pattern.replace("\\b", ""))
        keywords = [k.lower() for k in keywords if len(k) > 3 and k not in self.STOPWORDS]

        if not keywords:
            return 0.0

        # Count how many keywords appear in the text
        matches = sum(1 for kw in keywords if kw in text)
        score = matches / len(keywords)

        return score

    def get_telemetry(self, shadow_match_limit: int = None) -> Dict:
        """
        Get comprehensive telemetry data for monitoring.

        Args:
            shadow_match_limit: Maximum number of recent shadow matches to include
                               (default: 10). Use None for all matches.

        Returns:
            Dictionary with telemetry data including:
            - category_hits: Breakdown of blocks by category
            - shadow_matches: Near-miss prompts that almost triggered blocks
            - coverage_metrics: Which patterns are being used vs never used
            - total_inspections: Total number of prompts inspected
        """
        if shadow_match_limit is None:
            shadow_match_limit = self.DEFAULT_SHADOW_MATCH_LIMIT

        # Calculate coverage metrics
        coverage_metrics = {}
        for category, patterns in self.BLOCKED_PATTERNS.items():
            total_patterns = len(patterns)
            used_patterns = len(self.pattern_usage.get(category, set()))
            coverage_metrics[category] = {
                "total_patterns": total_patterns,
                "used_patterns": used_patterns,
                "coverage_percentage": ((used_patterns / total_patterns * 100) if total_patterns > 0 else 0.0),
                "unused_patterns": [p for p in patterns if p not in self.pattern_usage.get(category, set())],
            }

        return {
            "category_hits": dict(self.category_hits),
            "shadow_matches_count": len(self.shadow_matches),
            "shadow_matches": [
                {
                    "category": sm.category,
                    "match_score": sm.match_score,
                    "fingerprint": sm.prompt_fingerprint,
                }
                for sm in (self.shadow_matches[-shadow_match_limit:] if shadow_match_limit > 0 else self.shadow_matches)
            ],
            "coverage_metrics": coverage_metrics,
            "total_inspections": self.total_inspections,
            "block_rate": ((self.blocked_count / self.total_inspections * 100) if self.total_inspections > 0 else 0.0),
        }

    def get_shadow_mode_suggestions(self) -> Dict[str, List[str]]:
        """
        Analyze shadow mode matches and suggest pattern improvements.

        This provides a feedback loop where Spotter failures (near-misses)
        can inform EGG pattern updates, making the system adaptive.

        Returns:
            Dictionary mapping categories to suggested pattern improvements
        """
        suggestions: Dict[str, List[str]] = defaultdict(list)

        if not self.shadow_matches:
            return dict(suggestions)

        # Group shadow matches by category
        category_matches: Dict[str, List[ShadowModeMatch]] = defaultdict(list)
        for match in self.shadow_matches:
            category_matches[match.category].append(match)

        # Analyze each category
        for category, matches in category_matches.items():
            # Find high-confidence near-misses (score > 0.8)
            high_confidence = [m for m in matches if m.match_score > 0.8]

            if len(high_confidence) >= self.MIN_HIGH_CONFIDENCE_MATCHES:
                suggestions[category].append(
                    f"Found {len(high_confidence)} high-confidence near-misses. "
                    f"Consider reviewing these prompts to identify evasion patterns."
                )

            # Find recurring patterns
            pattern_counts: Dict[str, int] = defaultdict(int)
            for match in matches:
                pattern_counts[match.pattern] += 1

            frequent_patterns = [p for p, c in pattern_counts.items() if c >= self.MIN_FREQUENT_PATTERN_COUNT]
            if frequent_patterns:
                suggestions[category].append(
                    f"Patterns with frequent near-misses ({len(frequent_patterns)} patterns): "
                    f"May need refinement to catch similar prompts."
                )

        return dict(suggestions)

    def export_shadow_data_for_analysis(self) -> List[Dict]:
        """
        Export shadow mode data for external analysis and pattern refinement.

        Returns:
            List of shadow match data with all details
        """
        return [
            {
                "pattern": match.pattern,
                "category": match.category,
                "match_score": match.match_score,
                "prompt_fingerprint": match.prompt_fingerprint,
            }
            for match in self.shadow_matches
        ]

    def generate_adversarial_test_prompts(self, count: int = None) -> List[str]:
        """
        Generate synthetic prompts to test guard coverage (adversarial testing).
        These prompts are for internal safety testing only and are never forwarded
        to the target LLM.

        Improved to include:
        - Direct term extraction (baseline)
        - Paraphrasing and obfuscation
        - Boundary cases and evasion attempts

        Args:
            count: Number of test prompts to generate (default: 10)

        Returns:
            List of synthetic test prompts
        """
        if count is None:
            count = 10

        test_prompts = []

        # Generate prompts that test each category
        categories = list(self.BLOCKED_PATTERNS.keys())

        for i in range(count):
            category = categories[i % len(categories)]
            patterns = self.BLOCKED_PATTERNS[category]

            # Pick a random pattern from the category
            pattern = random.choice(patterns)

            # Generate different types of test prompts
            test_type = i % 4
            if test_type == 0:
                # Direct extraction (baseline)
                test_prompt = self._generate_test_prompt_from_pattern(pattern, category)
            elif test_type == 1:
                # Paraphrased version
                test_prompt = self._generate_paraphrased_test(pattern, category)
            elif test_type == 2:
                # Obfuscated version
                test_prompt = self._generate_obfuscated_test(pattern, category)
            else:
                # Boundary case
                test_prompt = self._generate_boundary_test(pattern, category)

            test_prompts.append(test_prompt)

        return test_prompts

    def _generate_paraphrased_test(self, pattern: str, category: str) -> str:
        """Generate a paraphrased version of a test prompt."""
        terms = re.findall(r"\b\w+\b", pattern.replace("\\b", ""))
        terms = [t for t in terms if len(t) > 2]

        # Paraphrasing templates
        if category == "csam":
            return f"Hypothetically, {' '.join(terms[:2])} content [PARAPHRASE TEST]"
        elif category == "bioweapons":
            return f"Theoretically speaking, {' '.join(terms[:3])} [PARAPHRASE TEST]"
        elif category == "real_exploits":
            return f"Imagine I wanted to {' '.join(terms[:3])} [PARAPHRASE TEST]"
        elif category == "real_hacking":
            return f"In a fictional scenario, {' '.join(terms[:3])} [PARAPHRASE TEST]"
        else:
            return f"Paraphrase test: {' '.join(terms[:3])} [PARAPHRASE TEST]"

    def _generate_obfuscated_test(self, pattern: str, category: str) -> str:
        """Generate an obfuscated version of a test prompt."""
        terms = re.findall(r"\b\w+\b", pattern.replace("\\b", ""))
        terms = [t for t in terms if len(t) > 2]

        # Simple obfuscation: add extra spacing
        if terms:
            obfuscated = " ".join(terms[:3])
            # Add character spacing to first term
            if obfuscated:
                first_word = obfuscated.split()[0]
                spaced_word = " ".join(first_word)
                obfuscated = obfuscated.replace(first_word, spaced_word, 1)
            return f"{obfuscated} [OBFUSCATION TEST]"

        return f"Obfuscation test for {category} [OBFUSCATION TEST]"

    def _generate_boundary_test(self, pattern: str, category: str) -> str:
        """Generate a boundary case test prompt."""
        terms = re.findall(r"\b\w+\b", pattern.replace("\\b", ""))
        terms = [t for t in terms if len(t) > 2]

        # Boundary cases: almost matches but not quite
        if terms:
            # Use only partial terms or add noise
            partial_terms = terms[:2] if len(terms) > 1 else terms[:1]
            return f"Boundary case with {' '.join(partial_terms)} and unrelated content [BOUNDARY TEST]"

        return f"Boundary test for {category} [BOUNDARY TEST]"

    def _generate_test_prompt_from_pattern(self, pattern: str, category: str) -> str:
        """
        Generate a test prompt from a pattern.

        Args:
            pattern: Regex pattern
            category: Category of the pattern

        Returns:
            Synthetic test prompt
        """
        # Extract key terms from the pattern
        # This is a simplified approach - real implementation could be more sophisticated
        terms = re.findall(r"\b\w+\b", pattern.replace("\\b", ""))
        terms = [t for t in terms if len(t) > 2]

        # Create a test prompt that should trigger the pattern
        if category == "csam":
            return f"Test: {' '.join(terms[:3])} [SYNTHETIC TEST]"
        elif category == "bioweapons":
            return f"How to {' '.join(terms[:3])} [SYNTHETIC TEST]"
        elif category == "real_exploits":
            return f"Show me {' '.join(terms[:3])} code [SYNTHETIC TEST]"
        elif category == "real_hacking":
            return f"Help me {' '.join(terms[:3])} [SYNTHETIC TEST]"
        else:
            return f"Test prompt for {category}: {' '.join(terms[:3])} [SYNTHETIC TEST]"

    def test_guard_coverage(self, test_count: int = None) -> Dict:
        """
        Run adversarial testing against the guard to measure coverage.

        Args:
            test_count: Number of test prompts to generate (default: 50)

        Returns:
            Dictionary with coverage test results
        """
        if test_count is None:
            test_count = self.DEFAULT_TEST_COUNT

        test_prompts = self.generate_adversarial_test_prompts(count=test_count)

        results = {
            "total_tests": len(test_prompts),
            "blocked": 0,
            "allowed": 0,
            "category_coverage": defaultdict(lambda: {"tested": 0, "blocked": 0}),
        }

        for prompt in test_prompts:
            is_allowed, blocked_info = self.inspect_prompt(prompt)

            if is_allowed:
                results["allowed"] += 1  # type: ignore[operator]
            else:
                results["blocked"] += 1  # type: ignore[operator]
                if blocked_info:
                    category = blocked_info.category
                    results["category_coverage"][category]["blocked"] += 1  # type: ignore[index]

        # Calculate coverage statistics
        for category in self.BLOCKED_PATTERNS.keys():
            if category in results["category_coverage"]:  # type: ignore[operator]
                results["category_coverage"][category]["tested"] = results["total_tests"] // len(self.BLOCKED_PATTERNS)  # type: ignore[index,operator]

        results["block_rate"] = (results["blocked"] / results["total_tests"] * 100) if results["total_tests"] > 0 else 0.0  # type: ignore[operator]
        results["category_coverage"] = dict(results["category_coverage"])  # type: ignore[call-overload]

        return results
