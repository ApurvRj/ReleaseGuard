"""Prometheus query_range adapter for ReleaseGuard.

Converts standard Prometheus HTTP API `/api/v1/query_range` JSON payloads into
ReleaseGuard's `MetricsPayload` (and can optionally query a live Prometheus server).
"""

from __future__ import annotations

from typing import Any

import httpx
from pydantic import BaseModel, Field

from app.models import LogsPayload, MetricsPayload, PolicyConfig, ReleaseGuardInput, RunRequest


def extract_series_values(prom_response: dict[str, Any]) -> list[float]:
    """Parse a Prometheus `query_range` JSON payload into a flat float time series.

    If multiple series are returned, averages aligned values per timestamp index.
    """
    data = prom_response.get("data", {})
    results = data.get("result", [])
    if not results:
        return []

    by_ts: dict[float, list[float]] = {}
    for series in results:
        for pair in series.get("values", []):
            if len(pair) != 2:
                continue
            ts = float(pair[0])
            raw_val = pair[1]
            try:
                val = float(raw_val)
            except (TypeError, ValueError):
                continue
            if val == val:  # skip NaN
                by_ts.setdefault(ts, []).append(val)

    ordered = sorted(by_ts.items(), key=lambda item: item[0])
    return [sum(vals) / len(vals) for _, vals in ordered if vals]


def infer_interval_seconds(prom_response: dict[str, Any], default: int = 60) -> int:
    """Infer sampling step in seconds from the first returned Prometheus series."""
    results = prom_response.get("data", {}).get("result", [])
    if not results:
        return default
    values = results[0].get("values", [])
    if len(values) < 2:
        return default
    try:
        step = int(round(float(values[1][0]) - float(values[0][0])))
        return max(1, step)
    except (TypeError, ValueError):
        return default


def convert_prometheus_payloads(
    baseline_responses: dict[str, dict[str, Any]],
    canary_responses: dict[str, dict[str, Any]],
    interval_seconds: int | None = None,
) -> MetricsPayload:
    """Convert dicts of `{metric_name: prometheus_query_range_json}` into MetricsPayload."""
    baseline: dict[str, list[float]] = {}
    canary: dict[str, list[float]] = {}
    inferred_step: int | None = None

    for metric_name, payload in baseline_responses.items():
        baseline[metric_name] = extract_series_values(payload)
        if inferred_step is None:
            inferred_step = infer_interval_seconds(payload, default=60)

    for metric_name, payload in canary_responses.items():
        canary[metric_name] = extract_series_values(payload)
        if inferred_step is None:
            inferred_step = infer_interval_seconds(payload, default=60)

    return MetricsPayload(
        baseline=baseline,
        canary=canary,
        interval_seconds=interval_seconds or inferred_step or 60,
    )


class PrometheusIngestRequest(BaseModel):
    run_id: str | None = None
    service: str = Field(..., min_length=1)
    version: str = Field(..., min_length=1)
    baseline_version: str = Field(..., min_length=1)
    diff: str = ""
    baseline_prom: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Map of metric name -> Prometheus query_range response JSON for baseline.",
    )
    canary_prom: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Map of metric name -> Prometheus query_range response JSON for canary.",
    )
    interval_seconds: int | None = Field(default=None, ge=1)
    logs: LogsPayload = Field(default_factory=LogsPayload)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)

    def to_run_request(self) -> RunRequest:
        metrics = convert_prometheus_payloads(
            baseline_responses=self.baseline_prom,
            canary_responses=self.canary_prom,
            interval_seconds=self.interval_seconds,
        )
        kwargs: dict[str, Any] = {}
        if self.run_id:
            kwargs["run_id"] = self.run_id
        return RunRequest(
            **kwargs,
            input=ReleaseGuardInput(
                service=self.service,
                version=self.version,
                baseline_version=self.baseline_version,
                diff=self.diff,
                metrics=metrics,
                logs=self.logs,
                policy=self.policy,
            ),
        )


def fetch_prometheus_range(
    base_url: str,
    query: str,
    start: str | float,
    end: str | float,
    step: str = "60s",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Fetch a single metric range directly from a live Prometheus server."""
    url = f"{base_url.rstrip('/')}/api/v1/query_range"
    with httpx.Client(timeout=timeout) as client:
        resp = client.get(url, params={"query": query, "start": start, "end": end, "step": step})
        resp.raise_for_status()
        return resp.json()
