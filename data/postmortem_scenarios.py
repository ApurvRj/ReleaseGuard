"""Postmortem-inspired scenarios for ReleaseGuard evaluation.

Each scenario is clearly tagged with `source: "postmortem_inspired"` and models
a realistic failure pattern documented in public engineering postmortems
(synthetic metric series reconstructed to match the described failure mode).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np

from data.generator import DEFAULT_POLICY, HEALTHY_BASELINE_LOGS

ROOT = Path(__file__).resolve().parent.parent
SCENARIOS_DIR = ROOT / "data" / "scenarios"
CASES_PATH = ROOT / "eval" / "cases.jsonl"


def generate_postmortem_scenarios(seed: int = 2026) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    rng = np.random.default_rng(seed)
    items: list[tuple[dict[str, Any], dict[str, Any]]] = []

    # 1. Connection pool exhaustion after config change (DB pool reduced / leak)
    n = 30
    b1 = {
        "error_rate": [round(float(max(0.0, v)), 5) for v in rng.normal(0.003, 0.001, n)],
        "latency_p95_ms": [round(float(max(10.0, v)), 2) for v in rng.normal(145.0, 9.0, n)],
        "latency_p99_ms": [round(float(max(20.0, v)), 2) for v in rng.normal(240.0, 15.0, n)],
        "cpu": [round(float(np.clip(v, 1, 100)), 2) for v in rng.normal(38.0, 2.5, n)],
        "memory": [round(float(np.clip(v, 5, 100)), 2) for v in rng.normal(54.0, 1.5, n)],
    }
    # Ramps into pool exhaustion -> high latency + error spike + fatal log signature
    c1 = {
        "error_rate": [round(float(max(0.0, 0.003 + max(0, i - 10) * 0.006 + rng.normal(0, 0.002))), 5) for i in range(n)],
        "latency_p95_ms": [round(float(max(10.0, 145.0 + max(0, i - 8) * 18.0 + rng.normal(0, 10.0))), 2) for i in range(n)],
        "latency_p99_ms": [round(float(max(20.0, 240.0 + max(0, i - 8) * 32.0 + rng.normal(0, 18.0))), 2) for i in range(n)],
        "cpu": [round(float(np.clip(v, 1, 100)), 2) for v in rng.normal(41.0, 3.0, n)],
        "memory": [round(float(np.clip(v, 5, 100)), 2) for v in rng.normal(56.0, 1.5, n)],
    }
    items.append((
        {
            "run_id": "pm_pool_exhaustion",
            "input": {
                "service": "billing-api",
                "version": "4.8.0",
                "baseline_version": "4.7.3",
                "diff": """diff --git a/config/db.yaml b/config/db.yaml
--- a/config/db.yaml
+++ b/config/db.yaml
@@ -4,2 +4,2 @@
-max_open_conns: 50
+max_open_conns: 12
-conn_acquire_timeout_ms: 500
+conn_acquire_timeout_ms: 5000
""",
                "metrics": {"baseline": b1, "canary": c1, "interval_seconds": 60},
                "logs": {
                    "baseline": list(HEALTHY_BASELINE_LOGS),
                    "canary": list(HEALTHY_BASELINE_LOGS) + [
                        "2026-12-26T12:10:01Z FATAL billing-api req_id=pm001 ConnectionPoolExhausted waiting for db slot",
                        "2026-12-26T12:11:02Z FATAL billing-api req_id=pm002 ConnectionPoolExhausted waiting for db slot",
                        "2026-12-26T12:12:03Z FATAL billing-api req_id=pm003 ConnectionPoolExhausted waiting for db slot",
                    ],
                },
                "policy": dict(DEFAULT_POLICY),
            },
        },
        {
            "scenario_id": "pm_pool_exhaustion",
            "file": "data/scenarios/pm_pool_exhaustion.json",
            "source": "postmortem_inspired",
            "category": "postmortem_pool_exhaustion",
            "expected_verdicts": ["ROLLBACK"],
            "notes": "Inspired by public DB connection pool misconfiguration postmortems: pool shrinks, timeouts and errors ramp up.",
        },
    ))

    # 2. Unindexed SQL migration causing gradual read-latency regression (HOLD/ROLLBACK)
    b2 = {
        "error_rate": [round(float(max(0.0, v)), 5) for v in rng.normal(0.002, 0.0008, n)],
        "latency_p95_ms": [round(float(max(10.0, v)), 2) for v in rng.normal(120.0, 8.0, n)],
        "latency_p99_ms": [round(float(max(20.0, v)), 2) for v in rng.normal(210.0, 14.0, n)],
        "cpu": [round(float(np.clip(v, 1, 100)), 2) for v in rng.normal(35.0, 2.5, n)],
        "memory": [round(float(np.clip(v, 5, 100)), 2) for v in rng.normal(48.0, 1.5, n)],
    }
    c2 = {
        "error_rate": [round(float(max(0.0, v)), 5) for v in rng.normal(0.0022, 0.0008, n)],
        "latency_p95_ms": [round(float(max(10.0, v)), 2) for v in rng.normal(166.0, 11.0, n)],  # +38%
        "latency_p99_ms": [round(float(max(20.0, v)), 2) for v in rng.normal(298.0, 19.0, n)],  # +42%
        "cpu": [round(float(np.clip(v, 1, 100)), 2) for v in rng.normal(52.0, 3.0, n)],
        "memory": [round(float(np.clip(v, 5, 100)), 2) for v in rng.normal(48.5, 1.5, n)],
    }
    items.append((
        {
            "run_id": "pm_unindexed_query",
            "input": {
                "service": "orders-read-api",
                "version": "2.14.0",
                "baseline_version": "2.13.5",
                "diff": """diff --git a/migrations/20261220_order_status.sql b/migrations/20261220_order_status.sql
+++ b/migrations/20261220_order_status.sql
+ALTER TABLE orders ADD COLUMN fulfillment_state VARCHAR(24);
diff --git a/app/repository.py b/app/repository.py
+++ b/app/repository.py
+def list_pending():
+    return db.query("SELECT * FROM orders WHERE fulfillment_state = 'PENDING'")
""",
                "metrics": {"baseline": b2, "canary": c2, "interval_seconds": 60},
                "logs": {"baseline": list(HEALTHY_BASELINE_LOGS), "canary": list(HEALTHY_BASELINE_LOGS)},
                "policy": dict(DEFAULT_POLICY),
            },
        },
        {
            "scenario_id": "pm_unindexed_query",
            "file": "data/scenarios/pm_unindexed_query.json",
            "source": "postmortem_inspired",
            "category": "postmortem_missing_index",
            "expected_verdicts": ["HOLD", "ROLLBACK"],
            "notes": "Inspired by unindexed filter query postmortems: clean errors, clear p95/p99 and CPU rise after migration.",
        },
    ))

    # 3. Retry storm masking latency regression under fast-fail (conflicting signals -> NEEDS_REVIEW)
    b3 = {
        "error_rate": [round(float(max(0.0, v)), 5) for v in rng.normal(0.004, 0.001, n)],
        "latency_p95_ms": [round(float(max(10.0, v)), 2) for v in rng.normal(280.0, 15.0, n)],
        "latency_p99_ms": [round(float(max(20.0, v)), 2) for v in rng.normal(460.0, 22.0, n)],
        "cpu": [round(float(np.clip(v, 1, 100)), 2) for v in rng.normal(44.0, 2.5, n)],
        "memory": [round(float(np.clip(v, 5, 100)), 2) for v in rng.normal(50.0, 1.2, n)],
    }
    c3 = {
        "error_rate": [round(float(max(0.0, v)), 5) for v in rng.normal(0.017, 0.002, n)],  # +0.013 worse (below hard 0.02)
        "latency_p95_ms": [round(float(max(10.0, v)), 2) for v in rng.normal(170.0, 12.0, n)],  # fast-fail looks -39% better!
        "latency_p99_ms": [round(float(max(20.0, v)), 2) for v in rng.normal(290.0, 18.0, n)],
        "cpu": [round(float(np.clip(v, 1, 100)), 2) for v in rng.normal(43.0, 2.5, n)],
        "memory": [round(float(np.clip(v, 5, 100)), 2) for v in rng.normal(50.2, 1.2, n)],
    }
    items.append((
        {
            "run_id": "pm_fast_fail_timeout",
            "input": {
                "service": "checkout-gateway",
                "version": "5.3.0",
                "baseline_version": "5.2.9",
                "diff": """diff --git a/config/http_client.yaml b/config/http_client.yaml
--- a/config/http_client.yaml
+++ b/config/http_client.yaml
@@ -2,2 +2,2 @@
-timeout_ms: 800
+timeout_ms: 150
""",
                "metrics": {"baseline": b3, "canary": c3, "interval_seconds": 60},
                "logs": {
                    "baseline": list(HEALTHY_BASELINE_LOGS),
                    "canary": list(HEALTHY_BASELINE_LOGS) + [
                        "2026-12-26T12:20:01Z ERROR checkout-gateway req_id=ff101 UpstreamTimeout after 150ms",
                    ],
                },
                "policy": dict(DEFAULT_POLICY),
            },
        },
        {
            "scenario_id": "pm_fast_fail_timeout",
            "file": "data/scenarios/pm_fast_fail_timeout.json",
            "source": "postmortem_inspired",
            "category": "postmortem_fast_fail_timeout",
            "expected_verdicts": ["NEEDS_REVIEW"],
            "notes": "Aggressive timeout makes latency look better while failing more requests (classic conflicting dashboard signal).",
        },
    ))

    # 4. Cache memory leak from unbounded in-process dict (HOLD or ROLLBACK)
    n4 = 40
    b4 = {
        "error_rate": [round(float(max(0.0, v)), 5) for v in rng.normal(0.003, 0.001, n4)],
        "latency_p95_ms": [round(float(max(10.0, v)), 2) for v in rng.normal(95.0, 6.0, n4)],
        "cpu": [round(float(np.clip(v, 1, 100)), 2) for v in rng.normal(30.0, 2.0, n4)],
        "memory": [round(float(np.clip(v, 5, 100)), 2) for v in rng.normal(42.0, 1.0, n4)],
    }
    c4 = {
        "error_rate": [round(float(max(0.0, v)), 5) for v in rng.normal(0.0031, 0.001, n4)],
        "latency_p95_ms": [round(float(max(10.0, v)), 2) for v in rng.normal(96.0, 6.0, n4)],
        "cpu": [round(float(np.clip(v, 1, 100)), 2) for v in rng.normal(31.0, 2.0, n4)],
        "memory": [round(float(np.clip(42.0 + 0.75 * i + rng.normal(0, 0.8), 5, 99)), 2) for i in range(n4)],
    }
    items.append((
        {
            "run_id": "pm_unbounded_cache_leak",
            "input": {
                "service": "recommendations-api",
                "version": "3.7.0",
                "baseline_version": "3.6.4",
                "diff": """diff --git a/app/cache.py b/app/cache.py
+++ b/app/cache.py
+_LOCAL_CACHE = {}
+def memoize(key, val):
+    _LOCAL_CACHE[key] = val
""",
                "metrics": {"baseline": b4, "canary": c4, "interval_seconds": 60},
                "logs": {"baseline": list(HEALTHY_BASELINE_LOGS), "canary": list(HEALTHY_BASELINE_LOGS)},
                "policy": dict(DEFAULT_POLICY),
            },
        },
        {
            "scenario_id": "pm_unbounded_cache_leak",
            "file": "data/scenarios/pm_unbounded_cache_leak.json",
            "source": "postmortem_inspired",
            "category": "postmortem_memory_leak",
            "expected_verdicts": ["HOLD", "ROLLBACK"],
            "notes": "Inspired by unbounded in-process memoization cache leaks: errors and latency look flat while memory climbs linearly.",
        },
    ))

    return items


def append_postmortem_scenarios() -> int:
    SCENARIOS_DIR.mkdir(parents=True, exist_ok=True)
    existing_lines = []
    if CASES_PATH.exists():
        for line in CASES_PATH.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            if obj.get("source") != "postmortem_inspired":
                existing_lines.append(line)

    pm_items = generate_postmortem_scenarios()
    for payload, case in pm_items:
        (ROOT / case["file"]).write_text(json.dumps(payload, indent=2), encoding="utf-8")
        existing_lines.append(json.dumps(case))

    CASES_PATH.write_text("\n".join(existing_lines) + "\n", encoding="utf-8")
    return len(pm_items)


if __name__ == "__main__":
    count = append_postmortem_scenarios()
    print(f"Added {count} postmortem-inspired scenarios to {SCENARIOS_DIR} and {CASES_PATH}")
