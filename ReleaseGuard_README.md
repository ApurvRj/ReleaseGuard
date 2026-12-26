# ReleaseGuard: Deployment Risk and Canary Verdict Agent

> An AI-assisted release gate that compares a canary against its baseline, weighs the risk of the code change, and returns a verdict (promote, hold, or roll back) with the evidence behind it.

![status](https://img.shields.io/badge/status-in%20progress-orange) ![python](https://img.shields.io/badge/python-3.11+-blue)

## Problem Statement

Deciding whether to promote a canary is a high-stakes judgement made under time pressure. Engineers read dashboards by eye, miss slow regressions, over-react to noise, and have no consistent record of why a release was promoted or rolled back. Bad releases reach everyone, and false alarms waste time and block good releases.

## Solution

ReleaseGuard takes the change (a diff), canary and baseline metrics, and a sample of logs, then produces a verdict. Statistics decide what the data shows, rules set hard limits, and an LLM explains the result in plain language with cited evidence. The LLM never overrides a hard-fail rule, and uncertain or low-data cases are sent to a human instead of guessed.

**Advisory by design:** ReleaseGuard recommends a verdict. It does not trigger rollbacks itself.

## Architecture

```mermaid
flowchart LR
    A[Diff / PR] --> B[Change Analyzer<br/>size, files, config, DB, deps]
    M[Canary and baseline metrics] --> C[Metric Comparator<br/>statistical tests, thresholds]
    L[Log samples] --> D[Log Analyzer<br/>new error signatures]
    B --> E[Risk Scorer<br/>combine signals]
    C --> E
    D --> E
    E --> F{Hard rules<br/>violated?}
    F -- Yes --> G[Verdict: ROLLBACK]
    F -- No --> H[Reasoner<br/>LLM explains, cites evidence]
    H --> I{Enough data and<br/>confidence?}
    I -- Yes --> J[Verdict: PROMOTE or HOLD]
    I -- No --> K[Verdict: NEEDS REVIEW]
    G --> R[Report and audit record]
    J --> R
    K --> R
```

**Decision flow:**

1. **Analyze the change:** size of the diff, files touched, config or database migration changes, dependency updates, and whether tests changed with the code.
2. **Compare metrics:** error rate, latency (p50, p95, p99), saturation (CPU, memory) and any custom metrics, canary versus baseline, using statistical tests and a minimum sample size.
3. **Analyze logs:** find error signatures that appear in the canary but not in the baseline.
4. **Score the risk:** combine change risk and runtime evidence into one score with a breakdown.
5. **Apply hard rules:** clear violations (for example error rate above a limit) produce a rollback verdict immediately, with no LLM involved.
6. **Reason and explain:** the LLM writes the justification from the computed evidence only, and cites which signals drove the verdict.
7. **Gate on confidence:** too little data, conflicting signals, or high uncertainty produce NEEDS REVIEW.

## Design Decisions

| Decision | Reason |
|---|---|
| Statistics and rules decide, LLM explains | Numeric judgements should be reproducible, and the LLM should not invent a verdict |
| Hard rules can't be overridden by the LLM | A model must never talk a bad release into production |
| Minimum sample size before any verdict | Small canaries are noisy and produce false confidence |
| Compare canary to baseline, not to a fixed number | Normal traffic patterns vary, so the baseline is the fair reference |
| Advisory only | Automated rollbacks need much stronger evidence and operational controls |
| Audit record for every verdict | Releases need a traceable reason, not just a result |

## API Contract

Uses the same shape as the other tools in the suite (PipelineForge, MigrateMate, DeployDoctor, DesignLens). Define it with Pydantic.

**Request:** `POST /run`

```json
{
  "run_id": "uuid",
  "input": {
    "service": "checkout-api",
    "version": "1.4.2",
    "baseline_version": "1.4.1",
    "diff": "<git diff or PR summary>",
    "metrics": {
      "baseline": { "error_rate": [], "latency_p95_ms": [], "cpu": [] },
      "canary":   { "error_rate": [], "latency_p95_ms": [], "cpu": [] },
      "interval_seconds": 60
    },
    "logs": { "baseline": ["..."], "canary": ["..."] },
    "policy": { "max_error_rate_increase": 0.0, "max_p95_increase_pct": 0, "min_samples": 0 }
  }
}
```

**Response**

```json
{
  "run_id": "uuid",
  "tool": "releaseguard",
  "status": "verdict_ready",
  "confidence": 0.0,
  "needs_human_review": false,
  "review_reasons": [],
  "artifacts": {
    "verdict": "PROMOTE | HOLD | ROLLBACK | NEEDS_REVIEW",
    "risk_score": 0.0,
    "signals": [
      { "name": "error_rate", "baseline": 0.0, "canary": 0.0, "significant": false, "weight": 0.0 }
    ],
    "new_error_signatures": [],
    "change_risk": { "files_changed": 0, "touches_config": false, "touches_db_migration": false }
  },
  "report": {
    "explanation": "<LLM summary citing signals>",
    "rules_triggered": [],
    "samples_used": 0,
    "assumptions": []
  }
}
```

## Tech Stack

| Layer | Choice |
|---|---|
| Agent orchestration | LangGraph |
| Statistics | Python (NumPy, SciPy, pandas) |
| LLM | Gemini or Groq (swappable), used only for explanation and change analysis |
| Storage | PostgreSQL (audit records, run history) |
| API | FastAPI + Pydantic models |
| Frontend | Web UI with metric charts, hosted on Vercel |
| Eval | pytest + labelled scenario set |

## Project Structure

```
releaseguard/
├── app/
│   ├── graph.py              # LangGraph workflow
│   ├── nodes/                # change_analyzer, metrics, logs, scorer, rules, reasoner
│   ├── stats/                # comparison tests, thresholds, min-sample checks
│   ├── models.py             # Pydantic request/response contract
│   ├── policies.py           # default and custom hard rules
│   ├── prompts/
│   └── api.py
├── data/
│   ├── scenarios/            # labelled metric + diff + log scenarios
│   └── generator.py          # synthetic metric generator with injected faults
├── eval/
│   ├── cases.jsonl           # scenario, expected verdict, notes
│   └── run_eval.py
├── ui/
├── .env.example
└── README.md
```

## Getting Started

**Storage note:** Uses PostgreSQL (`psycopg`) when `DATABASE_URL` is `postgres://`/`postgresql://`, and defaults to local SQLite (`releaseguard_audit.db`) so it runs immediately without extra setup.

```bash
git clone https://github.com/<your-username>/releaseguard.git
cd releaseguard
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env             # optional: add LLM API key and Postgres DATABASE_URL
python -m data.generator         # generate 36 synthetic + 4 postmortem-inspired scenarios
pytest -v                        # run unit & integration tests
python eval/run_eval.py          # run 40-scenario eval vs threshold baseline
uvicorn app.api:app --reload     # API + web UI at http://127.0.0.1:8000/
```

**Extra endpoints:**
- `GET /health` — service status
- `POST /integrations/prometheus` — convert Prometheus `query_range` JSON payloads and run verdict
- `POST /webhooks/github-actions` — advisory CI/CD webhook returning `verdict` and `recommended_gate`
- `GET /runs`, `GET /runs/{run_id}` — persisted audit records
- `GET /scenarios`, `GET /scenarios/{scenario_id}` — labelled scenario catalog for the UI

## Evaluation Plan

**Dataset:** build 30 to 40 labelled scenarios using the synthetic generator, plus a few based on public incident postmortems. Be clear which are synthetic.

| Scenario type | Example | Expected verdict |
|---|---|---|
| Healthy | Canary matches baseline within noise | PROMOTE |
| Error spike | Error rate jumps after the change | ROLLBACK |
| Latency regression | p95 up by a clear margin | ROLLBACK or HOLD |
| Slow leak | Memory grows steadily over the window | HOLD or ROLLBACK |
| Noisy but healthy | High variance, no real change | PROMOTE |
| New error signature | New exception only in the canary | HOLD or ROLLBACK |
| Risky change, clean metrics | DB migration plus config change, healthy canary | HOLD |
| Too little data | Few samples | NEEDS REVIEW |
| Conflicting signals | Latency better, errors worse | NEEDS REVIEW |

Decide the expected verdict for each case before running anything, and write it down.

**Metrics to report (40 scenarios: 36 synthetic + 4 postmortem-inspired, deterministic explanation mode):**

| Metric | Result |
|---|---|
| Verdict accuracy (overall) | **40 / 40 (100.0%)** — synthetic: 36/36, postmortem-inspired: 4/4 |
| Out-of-sample synthetic seeds (7, 123, 999) | **35/36, 36/36, 36/36** (1 cautious HOLD on noisy healthy) |
| Bad releases missed (should have blocked, promoted) | **0** |
| False rollbacks (healthy release blocked) | **0** |
| Correct NEEDS REVIEW on low-data or conflicting cases | **9 / 9** |
| Hard rules overridden by the LLM | **0** (target 0; LLM skipped on hard-rule violations) |
| Same scenario, same verdict across 3 runs | **40 / 40** |
| Explanation cites only real computed signals | **40 / 40** (deterministic template mode; manual check pending for LLM mode) |
| Time to verdict (mean, median, p95, max) | **0.0033s, 0.0031s, 0.0036s, 0.0158s** |
| Baseline comparison: a plain threshold rule versus ReleaseGuard | **15 / 40 (37.5%)** vs **40 / 40 (100.0%)** (synthetic: 14/36, postmortem-inspired: 1/4) |

Always compare against a simple threshold-only rule. If ReleaseGuard doesn't beat it, report that honestly and explain what the extra layers add, such as the explanation and the change-risk signal.

## Business Impact

- Consistent, evidence-based release decisions instead of dashboard guesswork
- Fewer bad releases reaching all users, and fewer unnecessary rollbacks
- A clear audit trail for every promote and rollback decision

## Limitations

- Advisory only. It does not execute rollbacks.
- Evaluated mostly on synthetic scenarios, not on production traffic
- Statistical checks depend on enough samples and reasonably stable traffic
- Seasonal patterns, traffic shifts and dependency failures can look like regressions
- Change-risk scoring is heuristic and can be wrong
- Thresholds need tuning per service

## Roadmap

- [x] Pydantic contract and `/run` endpoint
- [x] Synthetic scenario generator with injected faults
- [x] Metric comparator with minimum-sample checks
- [x] Hard rules and policy config
- [x] Log signature comparison
- [x] Change analyzer for diffs
- [x] LLM reasoner with evidence citations (Gemini/Groq swappable + deterministic fallback)
- [x] Confidence gate and NEEDS REVIEW path
- [x] Evaluation set and results table (36 synthetic + 4 postmortem-inspired)
- [x] Metric charts in the UI (baseline vs canary)
- [x] Prometheus input adapter (`POST /integrations/prometheus`)
- [x] Harness or GitHub Actions webhook integration (`POST /webhooks/github-actions`)
- [ ] Feed failed releases to DeployDoctor for root cause analysis

## Author

**Apurv Raj**: AI/ML Engineer | [LinkedIn](https://www.linkedin.com/in/apurv-raj-319960179/) | [GitHub](https://github.com/ApurvRj/) | [Portfolio](https://folio-portfolio-beta.vercel.app)
