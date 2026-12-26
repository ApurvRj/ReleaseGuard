"""Risk scorer node: combines change risk, runtime metric signals, and new log signatures."""

from __future__ import annotations

from app.models import ChangeRisk, ErrorSignature, PolicyConfig, SignalResult


def _signal_risk(sig: SignalResult, policy: PolicyConfig) -> float:
    """Map an individual SignalResult to a [0, 1] risk contribution."""
    if sig.status == "insufficient_data" or sig.direction in ("unchanged", "better"):
        return 0.0

    lower = sig.name.lower()
    if sig.status == "critical":
        return 1.0

    if sig.status == "warn":
        # Scale warning intensity inside [0.45, 0.75] so warning-only regressions
        # map cleanly to HOLD unless compounded by independent severe signals.
        if "error" in lower and "rate" in lower and sig.delta is not None:
            span = max(policy.max_error_rate_increase - policy.warn_error_rate_increase, 1e-6)
            frac = max(0.0, min(1.0, (sig.delta - policy.warn_error_rate_increase) / span))
            return 0.45 + 0.30 * frac
        if "p95" in lower and sig.delta_pct is not None:
            span = max(policy.max_p95_increase_pct - policy.warn_p95_increase_pct, 1e-6)
            frac = max(0.0, min(1.0, (sig.delta_pct - policy.warn_p95_increase_pct) / span))
            return 0.45 + 0.25 * frac
        if "p99" in lower and sig.delta_pct is not None:
            span = max(policy.max_p99_increase_pct - policy.warn_p95_increase_pct, 1e-6)
            frac = max(0.0, min(1.0, (sig.delta_pct - policy.warn_p95_increase_pct) / span))
            return 0.42 + 0.25 * frac
        return 0.55

    # Significant "worse" direction below warning threshold still adds a small caution signal.
    return 0.25


def _log_risk(new_signatures: list[ErrorSignature]) -> float:
    if not new_signatures:
        return 0.0
    score = 0.0
    for sig in new_signatures:
        if sig.severity == "high":
            score += 0.55 if sig.canary_count == 1 else 0.75 if sig.canary_count == 2 else 0.95
        elif sig.severity == "medium":
            score += 0.22 if sig.canary_count == 1 else 0.42 if sig.canary_count < 5 else 0.58
        else:
            score += 0.08 if sig.canary_count < 5 else 0.15
    return min(1.0, round(score, 4))


def score_risk(
    signals: list[SignalResult],
    new_signatures: list[ErrorSignature],
    change_risk: ChangeRisk,
    policy: PolicyConfig,
) -> tuple[float, dict[str, float]]:
    """Compute overall risk score in [0, 1] and a transparent breakdown."""
    # Metric risk: take the highest weighted signal plus a bounded secondary contribution
    # so a single severe metric (e.g. steady memory leak or error creep) is never washed out
    # by unrelated healthy metrics.
    sig_risks: list[tuple[str, float, float]] = [
        (s.name, _signal_risk(s, policy), s.weight) for s in signals
    ]
    if sig_risks:
        weighted_vals = [r for _, r, _ in sig_risks if r > 0.0]
        if weighted_vals:
            weighted_vals.sort(reverse=True)
            primary = weighted_vals[0]
            secondary = sum(weighted_vals[1:]) * 0.15
            metrics_score = min(1.0, primary + secondary)
        else:
            metrics_score = 0.0
    else:
        metrics_score = 0.0

    logs_score = _log_risk(new_signatures)
    change_score = change_risk.score

    # Combine: runtime signals dominate, but high log risk or high static change risk
    # can independently push a release into HOLD.
    combined = max(
        metrics_score * 0.72 + logs_score * 0.18 + change_score * 0.10,
        metrics_score * 0.85,
        logs_score * 0.90,
        change_score * 0.70,
    )
    overall = round(min(1.0, combined), 4)

    breakdown: dict[str, float] = {
        "metrics_risk": round(metrics_score, 4),
        "logs_risk": round(logs_score, 4),
        "change_risk": round(change_score, 4),
    }
    return overall, breakdown
