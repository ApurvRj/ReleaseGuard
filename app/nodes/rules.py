"""Hard rules and confidence-gating node."""

from __future__ import annotations

from app.models import (
    ChangeRisk,
    ErrorSignature,
    PolicyConfig,
    RuleViolation,
    SignalResult,
    Verdict,
)
from app.policies import evaluate_hard_rules


def check_hard_rules(
    signals: list[SignalResult],
    new_signatures: list[ErrorSignature],
    policy: PolicyConfig,
) -> list[RuleViolation]:
    """Run deterministic policy hard rules."""
    return evaluate_hard_rules(signals, new_signatures, policy)


def evaluate_confidence_and_verdict(
    signals: list[SignalResult],
    new_signatures: list[ErrorSignature],
    change_risk: ChangeRisk,
    risk_score: float,
    violations: list[RuleViolation],
    policy: PolicyConfig,
) -> tuple[Verdict, float, bool, list[str]]:
    """Determine final verdict, confidence [0, 1], human-review flag, and reasons.

    Hard rule violations always take absolute precedence and return ROLLBACK.
    """
    # 1. Hard rules cannot be overridden by any downstream step or LLM.
    if violations:
        return Verdict.ROLLBACK, 0.95, False, []

    review_reasons: list[str] = []

    # 2. Check data sufficiency.
    if not signals:
        review_reasons.append("No metrics were provided to compare canary against baseline.")
    else:
        insufficient = [s for s in signals if s.status == "insufficient_data"]
        if len(insufficient) == len(signals):
            review_reasons.append(
                f"All {len(signals)} metric(s) have fewer than min_samples={policy.min_samples}."
            )
        elif insufficient:
            critical_insufficient = [
                s.name for s in insufficient
                if "error" in s.name.lower() or "p95" in s.name.lower() or "p99" in s.name.lower()
            ]
            if critical_insufficient or len(insufficient) > len(signals) / 2:
                names = ", ".join(s.name for s in insufficient)
                review_reasons.append(
                    f"Insufficient samples (<{policy.min_samples}) for key metric(s): {names}."
                )

    # 3. Check for conflicting runtime signals (e.g., latency materially improved
    #    while error rate materially worsened). Ignore tiny fluctuations (like -3% CPU)
    #    so random noise does not mask a real regression.
    def _is_materially_better(sig: SignalResult) -> bool:
        if sig.direction != "better" or not sig.significant:
            return False
        lower = sig.name.lower()
        if "error" in lower and "rate" in lower:
            return sig.delta is not None and abs(sig.delta) >= policy.warn_error_rate_increase
        return sig.delta_pct is not None and abs(sig.delta_pct) >= 10.0

    worse_sigs = [s for s in signals if s.direction == "worse" and s.status in ("warn", "critical")]
    better_sigs = [s for s in signals if _is_materially_better(s)]
    if worse_sigs and better_sigs:
        worse_names = ", ".join(s.name for s in worse_sigs)
        better_names = ", ".join(s.name for s in better_sigs)
        review_reasons.append(
            f"Conflicting signals: {worse_names} regressed while {better_names} improved."
        )

    # 4. Route low-data or conflicting cases to NEEDS_REVIEW instead of guessing.
    if review_reasons:
        confidence = 0.35 if any("Insufficient" in r or "No metrics" in r for r in review_reasons) else 0.45
        return Verdict.NEEDS_REVIEW, confidence, True, review_reasons

    # 5. Compute confidence from sample coverage and signal consistency.
    min_ratio = min(
        (min(s.samples_baseline, s.samples_canary) / max(policy.min_samples, 1) for s in signals),
        default=0.0,
    )
    sample_factor = min(1.0, 0.65 + 0.35 * min(min_ratio - 1.0, 2.0) / 2.0) if min_ratio >= 1.0 else 0.35

    # Borderline risk scores near a decision boundary reduce confidence slightly.
    dist_hold = abs(risk_score - policy.hold_risk_threshold)
    dist_rollback = abs(risk_score - policy.rollback_risk_threshold)
    boundary_dist = min(dist_hold, dist_rollback)
    clarity_factor = 0.85 if boundary_dist < 0.06 else 1.0
    confidence = round(min(0.96, max(0.50, sample_factor * clarity_factor)), 2)

    # 6. Determine verdict from risk score and static change-risk safeguard.
    if risk_score >= policy.rollback_risk_threshold:
        return Verdict.ROLLBACK, confidence, False, []

    if risk_score >= policy.hold_risk_threshold:
        return Verdict.HOLD, confidence, False, []

    # High-risk static changes (DB migration + config change) warrant a HOLD even with clean metrics.
    if change_risk.touches_db_migration and change_risk.touches_config:
        return Verdict.HOLD, min(confidence, 0.82), False, []

    # Any new medium/high error signature repeated >=2 times shouldn't auto-promote blindly.
    if any(s.severity in ("high", "medium") and s.canary_count >= 2 for s in new_signatures):
        return Verdict.HOLD, min(confidence, 0.80), False, []

    return Verdict.PROMOTE, confidence, False, []
