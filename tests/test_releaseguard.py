"""Unit and integration tests for ReleaseGuard."""

from __future__ import annotations

from unittest.mock import patch

import numpy as np
from fastapi.testclient import TestClient

from app.api import app, set_store
from app.graph import run_release_guard
from app.models import (
    LogsPayload,
    MetricsPayload,
    PolicyConfig,
    ReleaseGuardInput,
    RunRequest,
    Verdict,
)
from app.nodes.change_analyzer import analyze_change
from app.nodes.logs import analyze_logs
from app.storage import SQLiteAuditStore


def _healthy_series(seed: int = 1, n: int = 30) -> tuple[dict[str, list[float]], dict[str, list[float]]]:
    rng = np.random.default_rng(seed)
    base = {
        "error_rate": [float(max(0.0, v)) for v in rng.normal(0.004, 0.001, n)],
        "latency_p95_ms": [float(max(10.0, v)) for v in rng.normal(180.0, 10.0, n)],
        "cpu": [float(np.clip(v, 1.0, 100.0)) for v in rng.normal(40.0, 3.0, n)],
        "memory": [float(np.clip(v, 5.0, 100.0)) for v in rng.normal(52.0, 1.5, n)],
    }
    canary = {
        "error_rate": [float(max(0.0, v)) for v in rng.normal(0.004, 0.001, n)],
        "latency_p95_ms": [float(max(10.0, v)) for v in rng.normal(181.0, 10.0, n)],
        "cpu": [float(np.clip(v, 1.0, 100.0)) for v in rng.normal(40.5, 3.0, n)],
        "memory": [float(np.clip(v, 5.0, 100.0)) for v in rng.normal(52.2, 1.5, n)],
    }
    return base, canary


def test_change_analyzer_detects_db_config_and_missing_tests() -> None:
    diff = """diff --git a/migrations/001_init.sql b/migrations/001_init.sql
+++ b/migrations/001_init.sql
+ALTER TABLE users ADD COLUMN role TEXT;
diff --git a/config/app.yaml b/config/app.yaml
+++ b/config/app.yaml
+timeout: 30
diff --git a/app/auth.py b/app/auth.py
+++ b/app/auth.py
+def check_token():
+    return True
"""
    risk = analyze_change(diff)
    assert risk.files_changed == 3
    assert risk.touches_db_migration is True
    assert risk.touches_config is True
    assert risk.touches_auth_or_security is True
    assert risk.touches_tests is False
    assert risk.has_code_without_tests is True
    assert risk.score >= 0.70


def test_log_analyzer_clusters_volatile_tokens_and_filters_baseline() -> None:
    baseline = [
        "2026-12-26T10:00:00Z ERROR api req_id=aaa11111 upstream timeout to 10.0.0.1:5432",
    ]
    canary = [
        "2026-12-26T10:05:00Z ERROR api req_id=bbb22222 upstream timeout to 10.0.0.2:5432",
        "2026-12-26T10:05:01Z ERROR api req_id=ccc33333 KeyError: 'tenant_id'",
        "2026-12-26T10:05:02Z ERROR api req_id=ddd44444 KeyError: 'tenant_id'",
        "2026-12-26T10:05:03Z FATAL api req_id=eee55555 OutOfMemoryError heap exhausted",
    ]
    new_sigs = analyze_logs(baseline, canary)
    assert len(new_sigs) == 2
    assert new_sigs[0].severity == "high"
    assert "OutOfMemoryError" in new_sigs[0].signature
    assert new_sigs[1].severity == "medium"
    assert new_sigs[1].canary_count == 2


def test_hard_rule_skips_llm_and_forces_rollback(monkeypatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key-should-never-be-called")

    base, canary = _healthy_series()
    canary["error_rate"] = [0.06] * 30  # +0.056 above baseline

    req = RunRequest(
        run_id="hard-rule-test",
        input=ReleaseGuardInput(
            service="checkout-api",
            version="2.0.0",
            baseline_version="1.9.9",
            metrics=MetricsPayload(baseline=base, canary=canary),
        ),
    )

    with patch("app.nodes.reasoner._call_gemini") as mock_gemini:
        resp = run_release_guard(req)
        mock_gemini.assert_not_called()

    assert resp.artifacts.verdict == Verdict.ROLLBACK
    assert "hard_error_rate_increase" in resp.report.rules_triggered
    assert resp.report.explanation_source == "deterministic"
    assert resp.needs_human_review is False


def test_low_data_routes_to_needs_review() -> None:
    base, canary = _healthy_series(n=5)
    req = RunRequest(
        run_id="low-data-test",
        input=ReleaseGuardInput(
            service="checkout-api",
            version="1.0.1",
            baseline_version="1.0.0",
            metrics=MetricsPayload(baseline=base, canary=canary),
            policy=PolicyConfig(min_samples=20),
        ),
    )
    resp = run_release_guard(req)
    assert resp.artifacts.verdict == Verdict.NEEDS_REVIEW
    assert resp.needs_human_review is True
    assert resp.review_reasons


def test_conflicting_signals_route_to_needs_review() -> None:
    base, canary = _healthy_series(n=30)
    # Worse error rate (below hard rule 0.02) + much better latency
    canary["error_rate"] = [0.015] * 30
    canary["latency_p95_ms"] = [110.0] * 30
    req = RunRequest(
        run_id="conflict-test",
        input=ReleaseGuardInput(
            service="gateway-api",
            version="3.0.1",
            baseline_version="3.0.0",
            metrics=MetricsPayload(baseline=base, canary=canary),
        ),
    )
    resp = run_release_guard(req)
    assert resp.artifacts.verdict == Verdict.NEEDS_REVIEW
    assert resp.needs_human_review is True
    assert any("Conflicting signals" in r for r in resp.review_reasons)


def test_risky_change_with_clean_metrics_holds() -> None:
    base, canary = _healthy_series(n=30)
    diff = """diff --git a/migrations/002.sql b/migrations/002.sql
+++ b/migrations/002.sql
+ALTER TABLE orders ADD COLUMN note TEXT;
diff --git a/config/prod.yaml b/config/prod.yaml
+++ b/config/prod.yaml
+retries: 5
"""
    req = RunRequest(
        run_id="risky-clean-test",
        input=ReleaseGuardInput(
            service="orders-api",
            version="2.0.0",
            baseline_version="1.9.0",
            diff=diff,
            metrics=MetricsPayload(baseline=base, canary=canary),
        ),
    )
    resp = run_release_guard(req)
    assert resp.artifacts.verdict == Verdict.HOLD
    assert resp.artifacts.change_risk.touches_db_migration is True
    assert resp.artifacts.change_risk.touches_config is True


def test_slow_memory_leak_detected() -> None:
    base, canary = _healthy_series(n=35)
    canary["memory"] = [52.0 + 0.65 * i for i in range(35)]
    req = RunRequest(
        run_id="leak-test",
        input=ReleaseGuardInput(
            service="worker",
            version="1.1.0",
            baseline_version="1.0.0",
            metrics=MetricsPayload(baseline=base, canary=canary),
        ),
    )
    resp = run_release_guard(req)
    assert resp.artifacts.verdict in (Verdict.HOLD, Verdict.ROLLBACK)
    mem_sig = next(s for s in resp.artifacts.signals if s.name == "memory")
    assert mem_sig.significant is True
    assert mem_sig.direction == "worse"
    assert mem_sig.trend_slope_per_min is not None and mem_sig.trend_slope_per_min > 0


def test_api_run_and_audit_persistence(tmp_path) -> None:
    store = SQLiteAuditStore(str(tmp_path / "audit.db"))
    set_store(store)
    client = TestClient(app)

    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["tool"] == "releaseguard"

    base, canary = _healthy_series(n=30)
    payload = {
        "run_id": "api-run-001",
        "input": {
            "service": "checkout-api",
            "version": "1.4.2",
            "baseline_version": "1.4.1",
            "diff": "",
            "metrics": {"baseline": base, "canary": canary, "interval_seconds": 60},
            "logs": LogsPayload().model_dump(),
        },
    }
    resp = client.post("/run", json=payload)
    assert resp.status_code == 200
    body = resp.json()
    assert body["run_id"] == "api-run-001"
    assert body["tool"] == "releaseguard"
    assert body["status"] == "success"
    assert body["outcome"] == "PROMOTE"
    assert body["artifacts"]["verdict"] == "PROMOTE"
    assert body["error"] is None
    assert body["meta"]["contract_version"] == "0.1.0"
    assert body["meta"]["mode"] == "offline"
    assert body["meta"]["latency_ms"] >= 0.0

    fetched = client.get("/runs/api-run-001")
    assert fetched.status_code == 200
    assert fetched.json()["verdict"] == "PROMOTE"

    listing = client.get("/runs")
    assert listing.status_code == 200
    assert len(listing.json()) == 1

    missing = client.get("/runs/does-not-exist")
    assert missing.status_code == 404


def test_prometheus_adapter_and_endpoint(tmp_path) -> None:
    set_store(SQLiteAuditStore(str(tmp_path / "prom.db")))
    client = TestClient(app)

    def make_prom(vals: list[float]) -> dict:
        return {
            "status": "success",
            "data": {
                "resultType": "matrix",
                "result": [
                    {
                        "metric": {"service": "checkout"},
                        "values": [[1700000000 + i * 60, str(v)] for i, v in enumerate(vals)],
                    }
                ],
            },
        }

    base, canary = _healthy_series(n=25)
    canary["error_rate"] = [0.07] * 25  # hard rollback
    resp = client.post(
        "/integrations/prometheus",
        json={
            "run_id": "prom-001",
            "service": "checkout",
            "version": "1.5.0",
            "baseline_version": "1.4.9",
            "baseline_prom": {k: make_prom(v) for k, v in base.items()},
            "canary_prom": {k: make_prom(v) for k, v in canary.items()},
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["run_id"] == "prom-001"
    assert body["artifacts"]["verdict"] == "ROLLBACK"


def test_github_actions_webhook_and_ui_route(tmp_path) -> None:
    set_store(SQLiteAuditStore(str(tmp_path / "gh.db")))
    client = TestClient(app)

    ui = client.get("/")
    assert ui.status_code == 200
    assert "ReleaseGuard" in ui.text

    info = client.get("/info")
    assert info.status_code == 200
    assert "ReleaseGuard Guide" in info.text

    base, canary = _healthy_series(n=30)
    resp = client.post(
        "/webhooks/github-actions",
        json={
            "repository": "ApurvRj/checkout-api",
            "sha": "abcdef1234567890",
            "baseline_sha": "1111112222223333",
            "run_id": "gh-001",
            "metrics": {"baseline": base, "canary": canary, "interval_seconds": 60},
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["advisory_only"] is True
    assert body["verdict"] == "PROMOTE"
    assert body["recommended_gate"] == "pass"


def test_scenarios_endpoints(tmp_path) -> None:
    set_store(SQLiteAuditStore(str(tmp_path / "sc.db")))
    client = TestClient(app)

    listing = client.get("/scenarios")
    assert listing.status_code == 200
    data = listing.json()
    assert any(s["source"] == "postmortem_inspired" for s in data)
    assert any(s["source"] == "synthetic" for s in data)

    one = client.get("/scenarios/pm_pool_exhaustion")
    assert one.status_code == 200
    assert one.json()["input"]["service"] == "billing-api"

    bad = client.get("/scenarios/nonexistent_scenario")
    assert bad.status_code == 404


def test_prometheus_fetch_endpoint(tmp_path) -> None:
    set_store(SQLiteAuditStore(str(tmp_path / "prom_fetch.db")))
    client = TestClient(app)

    base, canary = _healthy_series(n=25)

    def fake_fetch(base_url: str, query: str, start, end, step: str = "60s", timeout: float = 10.0) -> dict:
        key = "error_rate" if "error" in query else "latency_p95_ms"
        vals = base[key] if "baseline" in query else canary[key]
        return {
            "status": "success",
            "data": {
                "resultType": "matrix",
                "result": [
                    {
                        "metric": {},
                        "values": [[1700000000 + i * 60, str(v)] for i, v in enumerate(vals)],
                    }
                ],
            },
        }

    with patch("app.api.fetch_prometheus_range", side_effect=fake_fetch):
        resp = client.post(
            "/integrations/prometheus/fetch",
            json={
                "run_id": "prom-fetch-001",
                "prometheus_url": "http://localhost:9090",
                "service": "checkout-api",
                "baseline_version": "1.0.0",
                "version": "1.0.1",
                "start": "2026-12-26T10:00:00Z",
                "end": "2026-12-26T10:25:00Z",
                "step": "60s",
                "baseline_queries": {
                    "error_rate": "baseline_error",
                    "latency_p95_ms": "baseline_latency",
                },
                "canary_queries": {
                    "error_rate": "canary_error",
                    "latency_p95_ms": "canary_latency",
                },
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["run_id"] == "prom-fetch-001"
    assert body["artifacts"]["verdict"] == "PROMOTE"


