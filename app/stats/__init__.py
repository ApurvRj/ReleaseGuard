"""Statistical comparison utilities for canary vs. baseline analysis."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from scipy import stats

from app.models import PolicyConfig, SignalResult
from app.policies import is_higher_worse, metric_weight


def _clean_series(values: list[float]) -> np.ndarray:
    arr = np.asarray(values, dtype=float)
    return arr[np.isfinite(arr)]


def _cohens_d(baseline: np.ndarray, canary: np.ndarray) -> float:
    n1, n2 = len(baseline), len(canary)
    if n1 < 2 or n2 < 2:
        return 0.0
    v1 = float(np.var(baseline, ddof=1))
    v2 = float(np.var(canary, ddof=1))
    pooled = ((n1 - 1) * v1 + (n2 - 1) * v2) / max(n1 + n2 - 2, 1)
    if pooled <= 1e-18:
        diff = float(np.mean(canary) - np.mean(baseline))
        return 0.0 if abs(diff) <= 1e-18 else math.copysign(10.0, diff)
    return float((np.mean(canary) - np.mean(baseline)) / math.sqrt(pooled))


def _relative_delta_pct(baseline_mean: float, canary_mean: float) -> float | None:
    if abs(baseline_mean) <= 1e-9:
        if abs(canary_mean) <= 1e-9:
            return 0.0
        return None
    return ((canary_mean - baseline_mean) / abs(baseline_mean)) * 100.0


def _trend_check(
    baseline: np.ndarray,
    canary: np.ndarray,
    interval_seconds: int,
) -> tuple[float, float, float]:
    """Compute normalized linear slope per minute, R^2, and p-value on canary.

    Normalized by baseline mean (when non-zero) so slopes represent fractional
    change per minute (e.g. 0.01 = +1% per minute).
    """
    n = len(canary)
    if n < 8:
        return 0.0, 0.0, 1.0
    x_minutes = np.arange(n, dtype=float) * (interval_seconds / 60.0)
    b_mean = float(np.mean(baseline)) if len(baseline) > 0 else 0.0
    scale = abs(b_mean) if abs(b_mean) > 1e-9 else 1.0
    # Subtract aligned baseline if equal length to remove shared traffic seasonality.
    if len(baseline) == n:
        y = (canary - baseline) / scale
    else:
        y = (canary - b_mean) / scale
    if float(np.std(y)) <= 1e-12:
        return 0.0, 0.0, 1.0
    res = stats.linregress(x_minutes, y)
    r2 = float(res.rvalue ** 2) if np.isfinite(res.rvalue) else 0.0
    slope = float(res.slope) if np.isfinite(res.slope) else 0.0
    p_val = float(res.pvalue) if np.isfinite(res.pvalue) else 1.0
    return slope, r2, p_val


def compare_metric(
    name: str,
    baseline_values: list[float],
    canary_values: list[float],
    interval_seconds: int,
    policy: PolicyConfig,
) -> SignalResult:
    """Compare one metric's canary series against its baseline series."""
    b = _clean_series(baseline_values)
    c = _clean_series(canary_values)
    nb, nc = len(b), len(c)
    weight = metric_weight(name)

    if nb < policy.min_samples or nc < policy.min_samples:
        return SignalResult(
            name=name,
            baseline=round(float(np.mean(b)), 6) if nb else None,
            canary=round(float(np.mean(c)), 6) if nc else None,
            significant=False,
            direction="insufficient_data",
            status="insufficient_data",
            samples_baseline=nb,
            samples_canary=nc,
            weight=weight,
            notes=f"Need at least {policy.min_samples} samples each (got baseline={nb}, canary={nc}).",
        )

    b_mean = float(np.mean(b))
    c_mean = float(np.mean(c))
    delta = c_mean - b_mean
    delta_pct = _relative_delta_pct(b_mean, c_mean)
    effect = _cohens_d(b, c)

    # Zero-variance edge case
    if float(np.std(b)) <= 1e-12 and float(np.std(c)) <= 1e-12:
        p_val = 0.0 if abs(delta) > 1e-12 else 1.0
        mw_p = p_val
    else:
        t_res = stats.ttest_ind(c, b, equal_var=False)
        p_val = float(t_res.pvalue) if np.isfinite(t_res.pvalue) else 1.0
        try:
            mw_res = stats.mannwhitneyu(c, b, alternative="two-sided")
            mw_p = float(mw_res.pvalue) if np.isfinite(mw_res.pvalue) else 1.0
        except ValueError:
            mw_p = 1.0

    # Combined conservative significance test: require parametric test AND
    # either non-parametric corroboration or large effect size.
    stat_sig = (p_val < policy.alpha) and (mw_p < policy.alpha or abs(effect) >= 0.8)
    # Require a meaningful standardized effect to suppress high-n tiny jitter.
    practical_sig = abs(effect) >= 0.35

    slope_per_min, r2, trend_p = _trend_check(b, c, interval_seconds)
    higher_worse = is_higher_worse(name)
    lower = name.lower()

    # Detect steady upward leak even if full-window mean shift is still small.
    has_upward_leak = (
        higher_worse
        and ("mem" in lower or "latency" in lower or "p95" in lower or "p99" in lower or "cpu" in lower)
        and slope_per_min >= policy.memory_leak_slope_threshold_per_min
        and r2 >= 0.55
        and trend_p < policy.alpha
    )

    significant = (stat_sig and practical_sig) or has_upward_leak

    notes_parts: list[str] = []
    if has_upward_leak:
        notes_parts.append(
            f"Upward trend detected: +{slope_per_min * 100:.2f}%/min (R^2={r2:.2f}, p={trend_p:.3g})."
        )

    # Determine direction (relative to service health)
    if not significant:
        direction = "unchanged"
    elif higher_worse:
        direction = "worse" if (delta > 0 or has_upward_leak) else "better"
    else:
        direction = "worse" if delta < 0 else "better"

    # Determine severity status based on policy thresholds
    status: str = "ok"
    if direction == "worse":
        if "error" in lower and "rate" in lower:
            if c_mean >= policy.max_error_rate_absolute or delta >= policy.max_error_rate_increase:
                status = "critical"
            elif delta >= policy.warn_error_rate_increase:
                status = "warn"
            else:
                status = "warn"
        elif "p99" in lower and delta_pct is not None:
            if delta_pct >= policy.max_p99_increase_pct:
                status = "critical"
            elif delta_pct >= policy.warn_p95_increase_pct:
                status = "warn"
        elif "p95" in lower and delta_pct is not None:
            if delta_pct >= policy.max_p95_increase_pct:
                status = "critical"
            elif delta_pct >= policy.warn_p95_increase_pct:
                status = "warn"
        elif "cpu" in lower and delta_pct is not None:
            if delta_pct >= policy.warn_cpu_increase_pct * 2.0:
                status = "critical"
            elif delta_pct >= policy.warn_cpu_increase_pct or has_upward_leak:
                status = "warn"
        elif "mem" in lower:
            if has_upward_leak and (
                (delta_pct is not None and delta_pct >= policy.warn_memory_increase_pct * 1.5)
                or slope_per_min >= policy.memory_leak_slope_threshold_per_min * 2.5
            ):
                status = "critical"
            elif has_upward_leak or (delta_pct is not None and delta_pct >= policy.warn_memory_increase_pct):
                status = "warn"
        else:
            custom_lim = policy.custom_max_increases_pct.get(name)
            if custom_lim is not None and delta_pct is not None and delta_pct >= custom_lim:
                status = "critical"
            elif delta_pct is not None and abs(delta_pct) >= 20.0:
                status = "warn"
            elif has_upward_leak:
                status = "warn"

    return SignalResult(
        name=name,
        baseline=round(b_mean, 6),
        canary=round(c_mean, 6),
        delta=round(delta, 6),
        delta_pct=round(delta_pct, 2) if delta_pct is not None else None,
        p_value=round(p_val, 6),
        effect_size=round(effect, 4),
        trend_slope_per_min=round(slope_per_min, 6),
        trend_r2=round(r2, 4),
        trend_p_value=round(trend_p, 6),
        significant=significant,
        direction=direction,  # type: ignore[arg-type]
        status=status,  # type: ignore[arg-type]
        samples_baseline=nb,
        samples_canary=nc,
        weight=weight,
        notes=" ".join(notes_parts) if notes_parts else None,
    )


def summarize_metrics(
    baseline: dict[str, list[float]],
    canary: dict[str, list[float]],
    interval_seconds: int,
    policy: PolicyConfig,
) -> tuple[list[SignalResult], int]:
    """Compare all shared metrics and return (signals, min_effective_samples_used)."""
    all_keys = sorted(set(baseline.keys()) | set(canary.keys()))
    signals: list[SignalResult] = []
    sample_counts: list[int] = []

    for key in all_keys:
        b_vals = baseline.get(key, [])
        c_vals = canary.get(key, [])
        sig = compare_metric(key, b_vals, c_vals, interval_seconds, policy)
        signals.append(sig)
        sample_counts.append(min(sig.samples_baseline, sig.samples_canary))

    samples_used = min(sample_counts) if sample_counts else 0
    return signals, samples_used


def simple_threshold_baseline_verdict(
    baseline: dict[str, list[float]],
    canary: dict[str, list[float]],
    policy: PolicyConfig,
) -> str:
    """Naive mean-threshold rule used as the benchmark baseline in evaluation.

    Does NOT perform statistical tests, min-sample checks, trend/leak checks,
    log analysis, or change-risk analysis.
    """
    err_b = _clean_series(baseline.get("error_rate", []))
    err_c = _clean_series(canary.get("error_rate", []))
    if len(err_b) > 0 and len(err_c) > 0:
        if float(np.mean(err_c)) - float(np.mean(err_b)) >= policy.max_error_rate_increase:
            return "ROLLBACK"
        if float(np.mean(err_c)) >= policy.max_error_rate_absolute:
            return "ROLLBACK"

    p95_b = _clean_series(baseline.get("latency_p95_ms", []))
    p95_c = _clean_series(canary.get("latency_p95_ms", []))
    if len(p95_b) > 0 and len(p95_c) > 0 and float(np.mean(p95_b)) > 0:
        pct = ((float(np.mean(p95_c)) - float(np.mean(p95_b))) / float(np.mean(p95_b))) * 100.0
        if pct >= policy.max_p95_increase_pct:
            return "ROLLBACK"

    return "PROMOTE"


def compute_sample_stats_summary(signals: list[SignalResult]) -> dict[str, Any]:
    """Compact summary dictionary for reasoner/report metadata."""
    return {
        "total_metrics": len(signals),
        "insufficient_data": [s.name for s in signals if s.status == "insufficient_data"],
        "worse": [s.name for s in signals if s.direction == "worse"],
        "better": [s.name for s in signals if s.direction == "better"],
        "critical": [s.name for s in signals if s.status == "critical"],
        "warn": [s.name for s in signals if s.status == "warn"],
    }
