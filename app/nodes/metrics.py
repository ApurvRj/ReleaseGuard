"""Metric comparator node wrapping statistical tests."""

from __future__ import annotations

from app.models import MetricsPayload, PolicyConfig, SignalResult
from app.stats import summarize_metrics


def analyze_metrics(
    metrics: MetricsPayload,
    policy: PolicyConfig,
) -> tuple[list[SignalResult], int]:
    """Run statistical canary-vs-baseline comparisons for all metrics."""
    return summarize_metrics(
        baseline=metrics.baseline,
        canary=metrics.canary,
        interval_seconds=metrics.interval_seconds,
        policy=policy,
    )
