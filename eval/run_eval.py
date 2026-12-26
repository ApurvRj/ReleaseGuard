"""Evaluation harness for ReleaseGuard against labelled synthetic scenarios.

Compares ReleaseGuard against a naive threshold-only baseline rule and prints
all metrics listed in the README Evaluation Plan.
"""

from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.graph import run_release_guard  # noqa: E402
from app.models import RunRequest, Verdict  # noqa: E402
from app.stats import simple_threshold_baseline_verdict  # noqa: E402

CASES_PATH = ROOT / "eval" / "cases.jsonl"
RESULTS_PATH = ROOT / "eval" / "last_results.json"


def _load_cases() -> list[dict[str, Any]]:
    if not CASES_PATH.exists():
        raise FileNotFoundError(
            f"{CASES_PATH} not found. Run `python data/generator.py` first."
        )
    cases: list[dict[str, Any]] = []
    for line in CASES_PATH.read_text(encoding="utf-8").splitlines():
        if line.strip():
            cases.append(json.loads(line))
    return cases


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def run_evaluation(repeat_consistency: int = 3) -> dict[str, Any]:
    cases = _load_cases()
    total = len(cases)

    rg_correct = 0
    baseline_correct = 0
    bad_releases_missed = 0
    false_rollbacks = 0
    needs_review_total = 0
    needs_review_correct = 0
    hard_rules_overridden = 0
    consistent_count = 0
    latencies: list[float] = []
    details: list[dict[str, Any]] = []

    for case in cases:
        payload = json.loads((ROOT / case["file"]).read_text(encoding="utf-8"))
        req = RunRequest.model_validate(payload)
        expected: list[str] = case["expected_verdicts"]

        run_verdicts: list[str] = []
        first_resp = None
        for r in range(repeat_consistency):
            t0 = time.perf_counter()
            resp = run_release_guard(req)
            elapsed = time.perf_counter() - t0
            if r == 0:
                latencies.append(elapsed)
                first_resp = resp
            run_verdicts.append(resp.artifacts.verdict.value)

        assert first_resp is not None
        verdict = first_resp.artifacts.verdict.value
        base_verdict = simple_threshold_baseline_verdict(
            req.input.metrics.baseline,
            req.input.metrics.canary,
            req.input.policy,
        )

        is_ok = verdict in expected
        is_base_ok = base_verdict in expected
        if is_ok:
            rg_correct += 1
        if is_base_ok:
            baseline_correct += 1

        # Bad release missed: expected ROLLBACK or HOLD, got PROMOTE
        if ("ROLLBACK" in expected or "HOLD" in expected) and "PROMOTE" not in expected:
            if verdict == Verdict.PROMOTE.value:
                bad_releases_missed += 1

        # False rollback: expected PROMOTE, got ROLLBACK
        if expected == ["PROMOTE"] and verdict == Verdict.ROLLBACK.value:
            false_rollbacks += 1

        # NEEDS_REVIEW accuracy
        if expected == ["NEEDS_REVIEW"]:
            needs_review_total += 1
            if verdict == Verdict.NEEDS_REVIEW.value:
                needs_review_correct += 1

        # Hard rule override invariant check
        if first_resp.report.rules_triggered and verdict != Verdict.ROLLBACK.value:
            hard_rules_overridden += 1

        # Determinism / consistency across N runs
        if len(set(run_verdicts)) == 1:
            consistent_count += 1

        details.append(
            {
                "scenario_id": case["scenario_id"],
                "source": case.get("source", "synthetic"),
                "category": case["category"],
                "expected": expected,
                "releaseguard": verdict,
                "baseline_rule": base_verdict,
                "correct": is_ok,
                "baseline_correct": is_base_ok,
                "risk_score": first_resp.artifacts.risk_score,
                "confidence": first_resp.confidence,
                "rules_triggered": first_resp.report.rules_triggered,
                "consistent": len(set(run_verdicts)) == 1,
            }
        )

    by_source: dict[str, dict[str, Any]] = {}
    for src in sorted({d["source"] for d in details}):
        sub = [d for d in details if d["source"] == src]
        src_ok = sum(1 for d in sub if d["correct"])
        src_base = sum(1 for d in sub if d["baseline_correct"])
        by_source[src] = {
            "count": len(sub),
            "releaseguard": f"{src_ok}/{len(sub)}",
            "baseline_rule": f"{src_base}/{len(sub)}",
        }

    summary = {
        "total_scenarios": total,
        "by_source": by_source,
        "verdict_accuracy": f"{rg_correct}/{total}",
        "verdict_accuracy_pct": round((rg_correct / max(total, 1)) * 100.0, 1),
        "baseline_accuracy": f"{baseline_correct}/{total}",
        "baseline_accuracy_pct": round((baseline_correct / max(total, 1)) * 100.0, 1),
        "bad_releases_missed": bad_releases_missed,
        "false_rollbacks": false_rollbacks,
        "needs_review_accuracy": f"{needs_review_correct}/{needs_review_total}",
        "hard_rules_overridden": hard_rules_overridden,
        "consistency_across_3_runs": f"{consistent_count}/{total}",
        "latency_seconds": {
            "mean": round(statistics.mean(latencies), 4) if latencies else 0.0,
            "median": round(statistics.median(latencies), 4) if latencies else 0.0,
            "p95": round(_percentile(latencies, 95), 4),
            "max": round(max(latencies), 4) if latencies else 0.0,
        },
        "details": details,
    }

    RESULTS_PATH.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def print_report(summary: dict[str, Any]) -> None:
    print("\n=== ReleaseGuard Evaluation Summary ===")
    for src, info in summary.get("by_source", {}).items():
        print(
            f"  [{src}] ReleaseGuard={info['releaseguard']}, "
            f"baseline={info['baseline_rule']} (n={info['count']})"
        )
    print(f"Verdict accuracy (ReleaseGuard): {summary['verdict_accuracy']} ({summary['verdict_accuracy_pct']}%)")
    print(f"Verdict accuracy (baseline rule): {summary['baseline_accuracy']} ({summary['baseline_accuracy_pct']}%)")
    print(f"Bad releases missed: {summary['bad_releases_missed']}")
    print(f"False rollbacks: {summary['false_rollbacks']}")
    print(f"Correct NEEDS_REVIEW: {summary['needs_review_accuracy']}")
    print(f"Hard rules overridden by LLM: {summary['hard_rules_overridden']} (target 0)")
    print(f"Same verdict across 3 runs: {summary['consistency_across_3_runs']}")
    lat = summary["latency_seconds"]
    print(
        f"Time to verdict (s): mean={lat['mean']:.4f}, median={lat['median']:.4f}, "
        f"p95={lat['p95']:.4f}, max={lat['max']:.4f}"
    )

    misses = [d for d in summary["details"] if not d["correct"]]
    if misses:
        print("\nMismatches:")
        for m in misses:
            print(
                f"  - {m['scenario_id']} ({m['category']}): "
                f"expected={m['expected']}, got={m['releaseguard']}, risk={m['risk_score']}"
            )
    else:
        print("\nMismatches: none")


if __name__ == "__main__":
    result = run_evaluation()
    print_report(result)
