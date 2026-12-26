"""Default policy settings and deterministic hard-rule evaluation."""

from __future__ import annotations

from app.models import ErrorSignature, PolicyConfig, RuleViolation, SignalResult

DEFAULT_POLICY = PolicyConfig()

# Higher-is-worse metrics by default; latency/error/saturation/cost rise means regression.
LOWER_IS_BETTER_KEYWORDS = (
    "error",
    "err",
    "latency",
    "p50",
    "p90",
    "p95",
    "p99",
    "duration",
    "cpu",
    "mem",
    "memory",
    "oom",
    "timeout",
    "retry",
    "queue",
    "backlog",
    "throttle",
)

HIGHER_IS_BETTER_KEYWORDS = (
    "throughput",
    "rps",
    "qps",
    "success",
    "availability",
    "hit_rate",
    "cache_hit",
)

# Relative importance weights for runtime metric signals in risk scoring.
DEFAULT_METRIC_WEIGHTS: dict[str, float] = {
    "error_rate": 0.40,
    "latency_p99_ms": 0.18,
    "latency_p95_ms": 0.22,
    "latency_p50_ms": 0.08,
    "memory": 0.12,
    "cpu": 0.08,
}


def metric_weight(name: str) -> float:
    lower = name.lower()
    if lower in DEFAULT_METRIC_WEIGHTS:
        return DEFAULT_METRIC_WEIGHTS[lower]
    if "error" in lower:
        return 0.35
    if "p99" in lower:
        return 0.16
    if "p95" in lower or "latency" in lower:
        return 0.20
    if "p50" in lower:
        return 0.08
    if "mem" in lower or "oom" in lower:
        return 0.12
    if "cpu" in lower:
        return 0.08
    return 0.10


def is_higher_worse(metric_name: str) -> bool:
    lower = metric_name.lower()
    if any(k in lower for k in HIGHER_IS_BETTER_KEYWORDS):
        return False
    return True


def evaluate_hard_rules(
    signals: list[SignalResult],
    new_signatures: list[ErrorSignature],
    policy: PolicyConfig,
) -> list[RuleViolation]:
    """Evaluate non-negotiable hard rules.

    Any returned violation forces an immediate ROLLBACK verdict without LLM involvement.
    Only evaluated on signals that meet minimum sample size (insufficient data routes to NEEDS_REVIEW).
    """
    violations: list[RuleViolation] = []
    by_name = {s.name: s for s in signals}

    for sig in signals:
        if sig.samples_baseline < policy.min_samples or sig.samples_canary < policy.min_samples:
            continue
        if sig.canary is None or sig.baseline is None or sig.delta is None:
            continue

        lower = sig.name.lower()

        # 1. Error rate hard rules
        if "error" in lower and "rate" in lower:
            if sig.canary >= policy.max_error_rate_absolute and sig.canary > sig.baseline:
                violations.append(
                    RuleViolation(
                        rule_id="hard_error_rate_absolute",
                        metric=sig.name,
                        message=(
                            f"{sig.name} reached {sig.canary:.4f}, exceeding hard ceiling "
                            f"{policy.max_error_rate_absolute:.4f} (baseline {sig.baseline:.4f})."
                        ),
                        observed=round(sig.canary, 6),
                        threshold=policy.max_error_rate_absolute,
                    )
                )
            elif sig.significant and sig.delta >= policy.max_error_rate_increase:
                violations.append(
                    RuleViolation(
                        rule_id="hard_error_rate_increase",
                        metric=sig.name,
                        message=(
                            f"{sig.name} increased by +{sig.delta:.4f} "
                            f"({sig.baseline:.4f} -> {sig.canary:.4f}, p={sig.p_value:.4g}), "
                            f"exceeding policy max increase {policy.max_error_rate_increase:.4f}."
                        ),
                        observed=round(sig.delta, 6),
                        threshold=policy.max_error_rate_increase,
                    )
                )

        # 2. p95 latency hard rule
        if "p95" in lower and sig.delta_pct is not None:
            if sig.significant and sig.delta_pct >= policy.max_p95_increase_pct:
                violations.append(
                    RuleViolation(
                        rule_id="hard_p95_latency_increase",
                        metric=sig.name,
                        message=(
                            f"{sig.name} regressed by +{sig.delta_pct:.1f}% "
                            f"({sig.baseline:.2f} -> {sig.canary:.2f}, p={sig.p_value:.4g}), "
                            f"exceeding policy max +{policy.max_p95_increase_pct:.1f}%."
                        ),
                        observed=round(sig.delta_pct, 2),
                        threshold=policy.max_p95_increase_pct,
                    )
                )

        # 3. p99 latency hard rule
        if "p99" in lower and sig.delta_pct is not None:
            if sig.significant and sig.delta_pct >= policy.max_p99_increase_pct:
                violations.append(
                    RuleViolation(
                        rule_id="hard_p99_latency_increase",
                        metric=sig.name,
                        message=(
                            f"{sig.name} regressed by +{sig.delta_pct:.1f}% "
                            f"({sig.baseline:.2f} -> {sig.canary:.2f}, p={sig.p_value:.4g}), "
                            f"exceeding policy max +{policy.max_p99_increase_pct:.1f}%."
                        ),
                        observed=round(sig.delta_pct, 2),
                        threshold=policy.max_p99_increase_pct,
                    )
                )

        # 4. Custom per-metric hard rules
        if sig.name in policy.custom_max_increases_pct and sig.delta_pct is not None:
            limit = policy.custom_max_increases_pct[sig.name]
            if sig.significant and sig.delta_pct >= limit:
                violations.append(
                    RuleViolation(
                        rule_id=f"hard_custom_{sig.name}",
                        metric=sig.name,
                        message=(
                            f"{sig.name} increased by +{sig.delta_pct:.1f}%, "
                            f"exceeding custom limit +{limit:.1f}%."
                        ),
                        observed=round(sig.delta_pct, 2),
                        threshold=limit,
                    )
                )

    # 5. Critical new crash/fatal/panic/OOM log signature appearing repeatedly in canary
    fatal_sigs = [
        s for s in new_signatures if s.severity == "high" and s.canary_count >= 3
    ]
    if fatal_sigs:
        top = fatal_sigs[0]
        # Avoid falsely rolling back solely on logs if we have zero valid metric samples?
        # Still, repeated fatal crashes unique to canary are a strong hard rule.
        has_enough_metrics = any(
            s.samples_baseline >= policy.min_samples and s.samples_canary >= policy.min_samples
            for s in signals
        )
        if has_enough_metrics or not by_name:
            violations.append(
                RuleViolation(
                    rule_id="hard_fatal_new_error_signature",
                    metric="logs",
                    message=(
                        f"New fatal error signature appeared {top.canary_count} times in canary "
                        f"(0 in baseline): {top.signature}"
                    ),
                    observed=float(top.canary_count),
                    threshold=3.0,
                )
            )

    return violations
