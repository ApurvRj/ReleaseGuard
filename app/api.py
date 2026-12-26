"""FastAPI service exposing ReleaseGuard's /run contract, integrations, audit history, and UI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import __version__
from app.adapters.prometheus import (
    PrometheusIngestRequest,
    convert_prometheus_payloads,
    fetch_prometheus_range,
)
from app.graph import run_release_guard
from app.models import AuditRecord, LogsPayload, MetricsPayload, PolicyConfig, ReleaseGuardInput, RunRequest, RunResponse
from app.storage import AuditStore, build_audit_store

load_dotenv()

ROOT = Path(__file__).resolve().parent.parent
UI_DIR = ROOT / "ui"
CASES_PATH = ROOT / "eval" / "cases.jsonl"

app = FastAPI(
    title="ReleaseGuard",
    description=(
        "Advisory-only deployment risk and canary verdict agent. "
        "Statistics and deterministic hard rules decide; the LLM only explains."
    ),
    version=__version__,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

_store: AuditStore | None = None


def get_store() -> AuditStore:
    global _store
    if _store is None:
        _store = build_audit_store()
    return _store


def set_store(store: AuditStore) -> None:
    """Allow tests to inject an isolated audit store."""
    global _store
    _store = store


class GitHubActionsWebhookPayload(BaseModel):
    """Advisory CI/CD webhook payload from GitHub Actions canary step."""

    repository: str = Field(..., min_length=1)
    sha: str = Field(..., min_length=1)
    baseline_sha: str = Field(default="baseline")
    run_id: str | None = None
    diff: str = ""
    metrics: MetricsPayload = Field(default_factory=MetricsPayload)
    logs: LogsPayload = Field(default_factory=LogsPayload)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "tool": "releaseguard", "version": __version__}


@app.post("/run", response_model=RunResponse)
def run_verdict(request: RunRequest) -> RunResponse:
    response = run_release_guard(request)
    get_store().save(request, response)
    return response


class PrometheusFetchRequest(BaseModel):
    """Pull baseline and canary time series directly from a live Prometheus server."""

    run_id: str | None = None
    prometheus_url: str = Field(..., min_length=1)
    service: str = Field(..., min_length=1)
    version: str = Field(..., min_length=1)
    baseline_version: str = Field(..., min_length=1)
    start: str | float = Field(..., description="Prometheus query_range start (RFC3339 or Unix timestamp).")
    end: str | float = Field(..., description="Prometheus query_range end (RFC3339 or Unix timestamp).")
    step: str = Field(default="60s")
    baseline_queries: dict[str, str] = Field(
        default_factory=dict,
        description="Map of metric name -> PromQL query for baseline.",
    )
    canary_queries: dict[str, str] = Field(
        default_factory=dict,
        description="Map of metric name -> PromQL query for canary.",
    )
    diff: str = ""
    logs: LogsPayload = Field(default_factory=LogsPayload)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)


@app.post("/integrations/prometheus", response_model=RunResponse)
def run_from_prometheus(payload: PrometheusIngestRequest) -> RunResponse:
    """Evaluate a canary using raw Prometheus `query_range` JSON payloads."""
    request = payload.to_run_request()
    response = run_release_guard(request)
    get_store().save(request, response)
    return response


@app.post("/integrations/prometheus/fetch", response_model=RunResponse)
def fetch_and_run_prometheus(payload: PrometheusFetchRequest) -> RunResponse:
    """Query a live Prometheus server for baseline/canary metrics and evaluate."""
    if not payload.baseline_queries or not payload.canary_queries:
        raise HTTPException(
            status_code=400,
            detail="Both baseline_queries and canary_queries must contain at least one metric.",
        )

    try:
        baseline_raw = {
            name: fetch_prometheus_range(
                base_url=payload.prometheus_url,
                query=query,
                start=payload.start,
                end=payload.end,
                step=payload.step,
            )
            for name, query in payload.baseline_queries.items()
            if query.strip()
        }
        canary_raw = {
            name: fetch_prometheus_range(
                base_url=payload.prometheus_url,
                query=query,
                start=payload.start,
                end=payload.end,
                step=payload.step,
            )
            for name, query in payload.canary_queries.items()
            if query.strip()
        }
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Failed to fetch metrics from Prometheus: {exc}",
        ) from exc

    metrics = convert_prometheus_payloads(baseline_raw, canary_raw)
    kwargs: dict[str, Any] = {}
    if payload.run_id:
        kwargs["run_id"] = payload.run_id
    request = RunRequest(
        **kwargs,
        input=ReleaseGuardInput(
            service=payload.service,
            version=payload.version,
            baseline_version=payload.baseline_version,
            diff=payload.diff,
            metrics=metrics,
            logs=payload.logs,
            policy=payload.policy,
        ),
    )
    response = run_release_guard(request)
    get_store().save(request, response)
    return response


@app.post("/webhooks/github-actions")
def github_actions_webhook(payload: GitHubActionsWebhookPayload) -> dict[str, Any]:
    """Advisory GitHub Actions webhook returning verdict + suggested exit gate."""
    kwargs: dict[str, Any] = {}
    if payload.run_id:
        kwargs["run_id"] = payload.run_id
    request = RunRequest(
        **kwargs,
        input=ReleaseGuardInput(
            service=payload.repository,
            version=payload.sha[:12],
            baseline_version=payload.baseline_sha[:12],
            diff=payload.diff,
            metrics=payload.metrics,
            logs=payload.logs,
            policy=payload.policy,
        ),
    )
    response = run_release_guard(request)
    get_store().save(request, response)
    verdict = response.artifacts.verdict.value
    return {
        "advisory_only": True,
        "verdict": verdict,
        "recommended_gate": "pass" if verdict == "PROMOTE" else "block",
        "result": response.model_dump(mode="json"),
    }


@app.get("/scenarios")
def list_scenarios() -> list[dict[str, Any]]:
    """Return metadata for available synthetic & postmortem-inspired scenarios."""
    if not CASES_PATH.exists():
        return []
    items: list[dict[str, Any]] = []
    for line in CASES_PATH.read_text(encoding="utf-8").splitlines():
        if line.strip():
            items.append(json.loads(line))
    return items


@app.get("/scenarios/{scenario_id}")
def get_scenario(scenario_id: str) -> dict[str, Any]:
    """Return the full request payload for a given scenario ID."""
    path = ROOT / "data" / "scenarios" / f"{scenario_id}.json"
    if not path.exists() or path.parent.resolve() != (ROOT / "data" / "scenarios").resolve():
        raise HTTPException(status_code=404, detail=f"Scenario {scenario_id!r} not found")
    return json.loads(path.read_text(encoding="utf-8"))


@app.get("/runs", response_model=list[AuditRecord])
def list_runs(limit: int = Query(default=50, ge=1, le=200)) -> list[AuditRecord]:
    return get_store().list_recent(limit=limit)


@app.get("/runs/{run_id}", response_model=AuditRecord)
def get_run(run_id: str) -> AuditRecord:
    record = get_store().get(run_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id!r} not found")
    return record


if UI_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(UI_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def serve_ui() -> FileResponse:
        return FileResponse(str(UI_DIR / "index.html"))

    @app.get("/info", include_in_schema=False)
    def serve_info() -> FileResponse:
        return FileResponse(str(UI_DIR / "info.html"))

    @app.get("/favicon.ico", include_in_schema=False)
    def serve_favicon() -> FileResponse:
        return FileResponse(str(UI_DIR / "icon.svg"), media_type="image/svg+xml")
