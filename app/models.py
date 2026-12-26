"""Pydantic request/response contract and internal domain models for ReleaseGuard."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field


class Verdict(str, Enum):
    PROMOTE = "PROMOTE"
    HOLD = "HOLD"
    ROLLBACK = "ROLLBACK"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class MetricsPayload(BaseModel):
    baseline: dict[str, list[float]] = Field(
        default_factory=dict,
        description="Time-series metrics for the baseline deployment.",
    )
    canary: dict[str, list[float]] = Field(
        default_factory=dict,
        description="Time-series metrics for the canary deployment.",
    )
    interval_seconds: int = Field(
        default=60,
        ge=1,
        description="Sampling interval in seconds between consecutive metric points.",
    )


class LogsPayload(BaseModel):
    baseline: list[str] = Field(default_factory=list)
    canary: list[str] = Field(default_factory=list)


class PolicyConfig(BaseModel):
    # Hard-fail thresholds (trigger immediate ROLLBACK without LLM)
    max_error_rate_increase: float = Field(
        default=0.02,
        ge=0.0,
        description="Absolute error-rate increase (e.g., 0.02 = +2 percentage points) that triggers rollback.",
    )
    max_error_rate_absolute: float = Field(
        default=0.10,
        ge=0.0,
        le=1.0,
        description="Absolute canary error rate hard ceiling that triggers rollback.",
    )
    max_p95_increase_pct: float = Field(
        default=50.0,
        ge=0.0,
        description="Relative p95 latency increase (%) that triggers hard rollback.",
    )
    max_p99_increase_pct: float = Field(
        default=75.0,
        ge=0.0,
        description="Relative p99 latency increase (%) that triggers hard rollback.",
    )
    # Soft/warning thresholds (contribute to risk score / HOLD verdict)
    warn_error_rate_increase: float = Field(default=0.005, ge=0.0)
    warn_p95_increase_pct: float = Field(default=20.0, ge=0.0)
    warn_cpu_increase_pct: float = Field(default=25.0, ge=0.0)
    warn_memory_increase_pct: float = Field(default=20.0, ge=0.0)
    # Statistical testing and sample gating
    min_samples: int = Field(
        default=20,
        ge=1,
        description="Minimum samples required in both baseline and canary per metric.",
    )
    alpha: float = Field(
        default=0.05,
        gt=0.0,
        lt=0.5,
        description="Significance level for statistical tests.",
    )
    # Trend / slow-leak detection
    memory_leak_slope_threshold_per_min: float = Field(
        default=0.005,
        ge=0.0,
        description="Minimum upward relative slope per minute to flag a steady leak.",
    )
    # Risk score thresholds
    hold_risk_threshold: float = Field(default=0.35, ge=0.0, le=1.0)
    rollback_risk_threshold: float = Field(default=0.75, ge=0.0, le=1.0)
    # Optional custom hard rules evaluated dynamically
    custom_max_increases_pct: dict[str, float] = Field(
        default_factory=dict,
        description="Per-metric relative increase (%) hard limit.",
    )


class ReleaseGuardInput(BaseModel):
    service: str = Field(..., min_length=1)
    version: str = Field(..., min_length=1)
    baseline_version: str = Field(..., min_length=1)
    diff: str = Field(default="")
    metrics: MetricsPayload = Field(default_factory=MetricsPayload)
    logs: LogsPayload = Field(default_factory=LogsPayload)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)


class RunRequest(BaseModel):
    run_id: str = Field(default_factory=lambda: str(uuid4()))
    input: ReleaseGuardInput


class SignalResult(BaseModel):
    name: str
    baseline: float | None = None
    canary: float | None = None
    delta: float | None = None
    delta_pct: float | None = None
    p_value: float | None = None
    effect_size: float | None = None
    trend_slope_per_min: float | None = None
    trend_r2: float | None = None
    trend_p_value: float | None = None
    significant: bool = False
    direction: Literal["worse", "better", "unchanged", "insufficient_data"] = "unchanged"
    status: Literal["ok", "warn", "critical", "insufficient_data"] = "ok"
    samples_baseline: int = 0
    samples_canary: int = 0
    weight: float = 0.0
    notes: str | None = None


class ErrorSignature(BaseModel):
    signature: str
    canary_count: int
    baseline_count: int = 0
    severity: Literal["high", "medium", "low"] = "medium"
    sample_line: str = ""


class ChangeRisk(BaseModel):
    files_changed: int = 0
    lines_added: int = 0
    lines_deleted: int = 0
    touches_config: bool = False
    touches_db_migration: bool = False
    touches_dependencies: bool = False
    touches_auth_or_security: bool = False
    touches_tests: bool = False
    has_code_without_tests: bool = False
    touched_files: list[str] = Field(default_factory=list)
    score: float = Field(default=0.0, ge=0.0, le=1.0)
    risk_factors: list[str] = Field(default_factory=list)


class RuleViolation(BaseModel):
    rule_id: str
    metric: str | None = None
    message: str
    observed: float | None = None
    threshold: float | None = None


class Artifacts(BaseModel):
    verdict: Verdict
    risk_score: float = Field(ge=0.0, le=1.0)
    risk_breakdown: dict[str, float] = Field(default_factory=dict)
    signals: list[SignalResult] = Field(default_factory=list)
    new_error_signatures: list[ErrorSignature] = Field(default_factory=list)
    change_risk: ChangeRisk = Field(default_factory=ChangeRisk)


class Report(BaseModel):
    explanation: str
    explanation_source: Literal["llm_gemini", "llm_groq", "deterministic"] = "deterministic"
    rules_triggered: list[str] = Field(default_factory=list)
    rule_violations: list[RuleViolation] = Field(default_factory=list)
    samples_used: int = 0
    assumptions: list[str] = Field(default_factory=list)
    cited_signals: list[str] = Field(default_factory=list)


class RunResponse(BaseModel):
    run_id: str
    tool: Literal["releaseguard"] = "releaseguard"
    status: Literal["verdict_ready"] = "verdict_ready"
    confidence: float = Field(ge=0.0, le=1.0)
    needs_human_review: bool = False
    review_reasons: list[str] = Field(default_factory=list)
    artifacts: Artifacts
    report: Report


class AuditRecord(BaseModel):
    run_id: str
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    service: str
    version: str
    baseline_version: str
    verdict: Verdict
    risk_score: float
    confidence: float
    needs_human_review: bool
    rules_triggered: list[str] = Field(default_factory=list)
    response: dict[str, Any]
