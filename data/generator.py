"""Synthetic canary-vs-baseline scenario generator for ReleaseGuard evaluation.

All generated scenarios are explicitly marked as synthetic (`source: "synthetic"`).
Produces 36 labelled scenarios across all 9 scenario families defined in the README
and writes them to `data/scenarios/` plus `eval/cases.jsonl`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
SCENARIOS_DIR = ROOT / "data" / "scenarios"
CASES_PATH = ROOT / "eval" / "cases.jsonl"

DEFAULT_POLICY = {
    "max_error_rate_increase": 0.02,
    "max_error_rate_absolute": 0.10,
    "max_p95_increase_pct": 50.0,
    "max_p99_increase_pct": 75.0,
    "warn_error_rate_increase": 0.005,
    "warn_p95_increase_pct": 20.0,
    "warn_cpu_increase_pct": 25.0,
    "warn_memory_increase_pct": 20.0,
    "min_samples": 20,
    "alpha": 0.05,
    "memory_leak_slope_threshold_per_min": 0.005,
    "hold_risk_threshold": 0.35,
    "rollback_risk_threshold": 0.75,
}

SMALL_SAFE_DIFF = """diff --git a/app/pricing.py b/app/pricing.py
--- a/app/pricing.py
+++ b/app/pricing.py
@@ -12,4 +12,5 @@ def apply_discount(total, pct):
-    return total * (1 - pct)
+    clamped = max(0.0, min(pct, 0.5))
+    return total * (1 - clamped)
diff --git a/tests/test_pricing.py b/tests/test_pricing.py
--- a/tests/test_pricing.py
+++ b/tests/test_pricing.py
@@ -5,0 +6,3 @@
+def test_discount_clamped():
+    assert apply_discount(100, 0.9) == 50
"""

RISKY_DB_CONFIG_DIFF = """diff --git a/migrations/20261226_add_idx.sql b/migrations/20261226_add_idx.sql
new file mode 100644
--- /dev/null
+++ b/migrations/20261226_add_idx.sql
@@ -0,0 +1,2 @@
+ALTER TABLE orders ADD COLUMN promo_code VARCHAR(32);
+CREATE INDEX idx_orders_promo ON orders(promo_code);
diff --git a/config/production.yaml b/config/production.yaml
--- a/config/production.yaml
+++ b/config/production.yaml
@@ -14,2 +14,2 @@
-db_pool_size: 40
+db_pool_size: 80
"""

HEALTHY_BASELINE_LOGS = [
    "2026-12-26T10:00:01Z INFO checkout-api req_id=abc12345 status=200 latency=118ms",
    "2026-12-26T10:01:12Z INFO checkout-api req_id=def67890 status=200 latency=124ms",
    "2026-12-26T10:02:05Z WARN checkout-api req_id=ghi11122 retrying upstream cache read",
]


def _base_metrics(
    rng: np.random.Generator,
    n: int = 30,
    err_mean: float = 0.004,
    err_std: float = 0.0015,
    p95_mean: float = 180.0,
    p95_std: float = 12.0,
    p99_mean: float = 310.0,
    p99_std: float = 20.0,
    cpu_mean: float = 42.0,
    cpu_std: float = 3.0,
    mem_mean: float = 55.0,
    mem_std: float = 1.5,
) -> dict[str, list[float]]:
    return {
        "error_rate": [round(float(max(0.0, v)), 5) for v in rng.normal(err_mean, err_std, n)],
        "latency_p95_ms": [round(float(max(10.0, v)), 2) for v in rng.normal(p95_mean, p95_std, n)],
        "latency_p99_ms": [round(float(max(20.0, v)), 2) for v in rng.normal(p99_mean, p99_std, n)],
        "cpu": [round(float(np.clip(v, 1.0, 100.0)), 2) for v in rng.normal(cpu_mean, cpu_std, n)],
        "memory": [round(float(np.clip(v, 5.0, 100.0)), 2) for v in rng.normal(mem_mean, mem_std, n)],
    }


def _make_scenario(
    scenario_id: str,
    category: str,
    expected_verdicts: list[str],
    notes: str,
    service: str,
    version: str,
    baseline_version: str,
    baseline: dict[str, list[float]],
    canary: dict[str, list[float]],
    diff: str = SMALL_SAFE_DIFF,
    baseline_logs: list[str] | None = None,
    canary_logs: list[str] | None = None,
    policy: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    payload = {
        "run_id": scenario_id,
        "input": {
            "service": service,
            "version": version,
            "baseline_version": baseline_version,
            "diff": diff,
            "metrics": {
                "baseline": baseline,
                "canary": canary,
                "interval_seconds": 60,
            },
            "logs": {
                "baseline": baseline_logs if baseline_logs is not None else list(HEALTHY_BASELINE_LOGS),
                "canary": canary_logs if canary_logs is not None else list(HEALTHY_BASELINE_LOGS),
            },
            "policy": policy or dict(DEFAULT_POLICY),
        },
    }
    case = {
        "scenario_id": scenario_id,
        "file": f"data/scenarios/{scenario_id}.json",
        "source": "synthetic",
        "category": category,
        "expected_verdicts": expected_verdicts,
        "notes": notes,
    }
    return payload, case


def generate_scenarios(seed: int = 42) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    rng = np.random.default_rng(seed)
    items: list[tuple[dict[str, Any], dict[str, Any]]] = []

    # 1. Healthy (4 scenarios -> PROMOTE)
    for i in range(1, 5):
        b = _base_metrics(rng, n=30)
        c = _base_metrics(rng, n=30)
        items.append(
            _make_scenario(
                f"healthy_{i:02d}",
                "healthy",
                ["PROMOTE"],
                "Canary metrics match baseline within normal noise.",
                service="checkout-api",
                version=f"1.4.{i}",
                baseline_version=f"1.4.{i - 1}",
                baseline=b,
                canary=c,
            )
        )

    # 2. Error spike (4 scenarios -> ROLLBACK)
    spikes = [0.035, 0.055, 0.085, 0.13]
    for i, spike in enumerate(spikes, start=1):
        b = _base_metrics(rng, n=30, err_mean=0.004)
        c = _base_metrics(rng, n=30, err_mean=0.004 + spike, err_std=0.004)
        items.append(
            _make_scenario(
                f"error_spike_{i:02d}",
                "error_spike",
                ["ROLLBACK"],
                f"Canary error rate jumped by +{spike:.3f}, violating hard rule.",
                service="payments-api",
                version=f"2.1.{i}",
                baseline_version=f"2.1.{i - 1}",
                baseline=b,
                canary=c,
                canary_logs=HEALTHY_BASELINE_LOGS
                + [
                    "2026-12-26T10:05:11Z ERROR payments-api req_id=x11111 UpstreamChargeTimeout",
                    "2026-12-26T10:06:12Z ERROR payments-api req_id=x22222 UpstreamChargeTimeout",
                ],
            )
        )

    # 3. Latency regression (4 scenarios -> ROLLBACK for severe, HOLD for moderate)
    lat_cases = [
        (1.30, ["HOLD"], "Moderate +30% p95 latency regression."),
        (1.40, ["HOLD"], "Moderate +40% p95 latency regression."),
        (1.65, ["ROLLBACK"], "Severe +65% p95 latency regression breaching hard rule."),
        (2.05, ["ROLLBACK"], "Severe +105% p95 latency regression breaching hard rule."),
    ]
    for i, (mult, exp, note) in enumerate(lat_cases, start=1):
        b = _base_metrics(rng, n=30, p95_mean=180.0, p99_mean=300.0)
        c = _base_metrics(
            rng,
            n=30,
            p95_mean=180.0 * mult,
            p95_std=15.0,
            p99_mean=300.0 * mult,
            p99_std=24.0,
        )
        items.append(
            _make_scenario(
                f"latency_regression_{i:02d}",
                "latency_regression",
                exp,
                note,
                service="search-api",
                version=f"3.0.{i}",
                baseline_version=f"3.0.{i - 1}",
                baseline=b,
                canary=c,
            )
        )

    # 4. Slow leak (4 scenarios -> HOLD or ROLLBACK)
    leak_rates = [0.45, 0.60, 0.90, 1.35]  # percentage points of memory per minute
    for i, slope in enumerate(leak_rates, start=1):
        n = 35
        b = _base_metrics(rng, n=n, mem_mean=50.0, mem_std=1.2)
        c = _base_metrics(rng, n=n, mem_mean=50.0, mem_std=1.2)
        t = np.arange(n, dtype=float)
        c["memory"] = [round(float(np.clip(v + slope * ti, 5.0, 99.0)), 2) for v, ti in zip(c["memory"], t)]
        items.append(
            _make_scenario(
                f"slow_leak_{i:02d}",
                "slow_leak",
                ["HOLD", "ROLLBACK"],
                f"Memory leaks steadily at ~+{slope:.2f} pct-pts/min over {n} min.",
                service="catalog-worker",
                version=f"1.9.{i}",
                baseline_version=f"1.9.{i - 1}",
                baseline=b,
                canary=c,
            )
        )

    # 5. Noisy but healthy (4 scenarios -> PROMOTE)
    for i in range(1, 5):
        b = _base_metrics(rng, n=30, err_mean=0.006, err_std=0.005, p95_mean=200.0, p95_std=55.0, cpu_mean=48.0, cpu_std=14.0)
        c = _base_metrics(rng, n=30, err_mean=0.0065, err_std=0.005, p95_mean=204.0, p95_std=55.0, cpu_mean=49.0, cpu_std=14.0)
        # Inject one transient spike in canary that would fool a naive threshold check or eye test
        if i % 2 == 0:
            c["latency_p95_ms"][5] = 430.0
        items.append(
            _make_scenario(
                f"noisy_healthy_{i:02d}",
                "noisy_but_healthy",
                ["PROMOTE"],
                "High variance with no statistically significant regression.",
                service="feed-service",
                version=f"4.2.{i}",
                baseline_version=f"4.2.{i - 1}",
                baseline=b,
                canary=c,
            )
        )

    # 6. New error signature (4 scenarios -> HOLD or ROLLBACK)
    sig_logs = [
        (["2026-12-26T10:10:01Z ERROR billing req_id=aa1111 KeyError: 'tax_region'",
          "2026-12-26T10:11:02Z ERROR billing req_id=bb2222 KeyError: 'tax_region'"], ["HOLD", "ROLLBACK"], "Repeated new KeyError in canary logs."),
        (["2026-12-26T10:10:01Z ERROR auth req_id=cc3333 TokenSignatureExpiredException",
          "2026-12-26T10:11:02Z ERROR auth req_id=dd4444 TokenSignatureExpiredException",
          "2026-12-26T10:12:03Z ERROR auth req_id=ee5555 TokenSignatureExpiredException"], ["HOLD", "ROLLBACK"], "New exception repeating 3 times in canary."),
        (["2026-12-26T10:10:01Z FATAL db-proxy req_id=ff6666 OutOfMemoryError in query planner",
          "2026-12-26T10:11:02Z FATAL db-proxy req_id=gg7777 OutOfMemoryError in query planner",
          "2026-12-26T10:12:03Z FATAL db-proxy req_id=hh8888 OutOfMemoryError in query planner"], ["ROLLBACK"], "Repeated fatal OOM signature triggers hard rule."),
        (["2026-12-26T10:10:01Z PANIC worker req_id=ii9999 runtime panic nil pointer dereference",
          "2026-12-26T10:11:02Z PANIC worker req_id=jj0000 runtime panic nil pointer dereference",
          "2026-12-26T10:12:03Z PANIC worker req_id=kk1111 runtime panic nil pointer dereference"], ["ROLLBACK"], "Repeated panic signature triggers hard rule."),
    ]
    for i, (extra_logs, exp, note) in enumerate(sig_logs, start=1):
        b = _base_metrics(rng, n=30)
        c = _base_metrics(rng, n=30)
        items.append(
            _make_scenario(
                f"new_error_sig_{i:02d}",
                "new_error_signature",
                exp,
                note,
                service="orders-api",
                version=f"2.5.{i}",
                baseline_version=f"2.5.{i - 1}",
                baseline=b,
                canary=c,
                canary_logs=HEALTHY_BASELINE_LOGS + extra_logs,
            )
        )

    # 7. Risky change, clean metrics (4 scenarios -> HOLD)
    for i in range(1, 5):
        b = _base_metrics(rng, n=30)
        c = _base_metrics(rng, n=30)
        items.append(
            _make_scenario(
                f"risky_change_clean_{i:02d}",
                "risky_change_clean_metrics",
                ["HOLD"],
                "DB migration + config change with clean canary metrics should hold for review.",
                service="ledger-api",
                version=f"5.0.{i}",
                baseline_version=f"5.0.{i - 1}",
                baseline=b,
                canary=c,
                diff=RISKY_DB_CONFIG_DIFF,
            )
        )

    # 8. Too little data (4 scenarios -> NEEDS_REVIEW)
    sample_sizes = [3, 6, 10, 15]
    for i, n_pts in enumerate(sample_sizes, start=1):
        b = _base_metrics(rng, n=n_pts)
        c = _base_metrics(rng, n=n_pts)
        items.append(
            _make_scenario(
                f"low_data_{i:02d}",
                "too_little_data",
                ["NEEDS_REVIEW"],
                f"Only {n_pts} samples (< min_samples=20).",
                service="notifications-api",
                version=f"1.2.{i}",
                baseline_version=f"1.2.{i - 1}",
                baseline=b,
                canary=c,
            )
        )

    # 9. Conflicting signals (4 scenarios -> NEEDS_REVIEW)
    for i in range(1, 5):
        b = _base_metrics(rng, n=30, err_mean=0.004, p95_mean=210.0, p99_mean=340.0)
        # Error rate clearly worse (below hard rule 0.02 so LLM/confidence gate runs),
        # while latency p95/p99 significantly improved.
        c = _base_metrics(
            rng,
            n=30,
            err_mean=0.015,
            err_std=0.002,
            p95_mean=135.0,
            p95_std=10.0,
            p99_mean=225.0,
            p99_std=16.0,
        )
        items.append(
            _make_scenario(
                f"conflicting_{i:02d}",
                "conflicting_signals",
                ["NEEDS_REVIEW"],
                "Error rate worsened significantly while p95/p99 latency improved significantly.",
                service="gateway-api",
                version=f"6.1.{i}",
                baseline_version=f"6.1.{i - 1}",
                baseline=b,
                canary=c,
            )
        )

    return items


def main() -> None:
    SCENARIOS_DIR.mkdir(parents=True, exist_ok=True)
    CASES_PATH.parent.mkdir(parents=True, exist_ok=True)

    # Clear old generated JSON files so reruns stay clean.
    for old_file in SCENARIOS_DIR.glob("*.json"):
        old_file.unlink()

    scenarios = generate_scenarios(seed=42)
    with CASES_PATH.open("w", encoding="utf-8") as cf:
        for payload, case in scenarios:
            out_path = ROOT / case["file"]
            out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            cf.write(json.dumps(case) + "\n")

    print(f"Generated {len(scenarios)} synthetic scenarios in {SCENARIOS_DIR}")
    print(f"Wrote labelled manifest to {CASES_PATH}")

    from data.postmortem_scenarios import append_postmortem_scenarios

    pm_count = append_postmortem_scenarios()
    print(f"Added {pm_count} postmortem-inspired scenarios (total {len(scenarios) + pm_count})")


if __name__ == "__main__":
    main()
