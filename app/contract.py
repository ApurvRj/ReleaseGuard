"""DevPilot Tool Integration Contract (v0.1.0) adapter for ReleaseGuard.

Matches the specification in devpilot_contract v0.1.0:
- Strict envelope schemas (extra="forbid" on RunRequest, RunResponse, Meta, ToolError, input)
- Permissive artifact schema (extra="allow")
- Enforces all response invariants with Pydantic v2 validators
- Thin adapter over ReleaseGuard's existing core logic (no changes to scoring, rules, or prompts)
"""

from __future__ import annotations

import os
from enum import Enum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app import __version__
from app.models import (
    LogsPayload,
    MetricsPayload,
    PolicyConfig,
    ReleaseGuardInput,
    RunRequest as InternalRunRequest,
    RunResponse as InternalRunResponse,
    Verdict,
)

CONTRACT_VERSION = "0.1.0"
TOOL_NAME = "releaseguard"


class Tool(str, Enum):
    DESIGNLENS = "designlens"
    PIPELINEFORGE = "pipelineforge"
    RELEASEGUARD = "releaseguard"
    DEPLOYDOCTOR = "deploydoctor"
    MIGRATEMATE = "migratemate"


class Status(str, Enum):
    SUCCESS = "success"
    NEEDS_REVIEW = "needs_review"
    FAILED = "failed"
    ERROR = "error"


class Mode(str, Enum):
    LIVE = "live"
    OFFLINE = "offline"
    MOCK = "mock"


class ToolError(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=1)
    message: str = Field(..., min_length=1)
    retryable: bool


class Meta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contract_version: str = CONTRACT_VERSION
    tool_version: str = __version__
    model: str | None = None
    mode: Mode
    latency_ms: float = Field(..., ge=0.0)


class ReleaseGuardContractInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service: str = Field(..., min_length=1)
    version: str = Field(..., min_length=1)
    baseline_version: str = Field(..., min_length=1)
    metrics: dict[str, Any]
    diff: str | None = None
    logs: dict[str, list[str]] | None = None
    policy: dict[str, Any] | None = None


class ReleaseGuardContractArtifacts(BaseModel):
    model_config = ConfigDict(extra="allow")

    verdict: Literal["PROMOTE", "HOLD", "ROLLBACK", "NEEDS_REVIEW"]
    risk_score: float = Field(..., ge=0.0)
    signals: list[dict[str, Any]] = Field(default_factory=list)
    new_error_signatures: list[str] = Field(default_factory=list)


class ContractRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(default_factory=lambda: str(uuid4()))
    parent_run_id: str | None = None
    input: dict[str, Any]
    options: dict[str, Any] = Field(default_factory=dict)


class ContractRunResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    tool: Tool = Tool.RELEASEGUARD
    status: Status
    outcome: str
    confidence: float = Field(..., ge=0.0, le=1.0)
    needs_human_review: bool = False
    review_reasons: list[str] = Field(default_factory=list)
    artifacts: dict[str, Any] = Field(default_factory=dict)
    report: dict[str, Any] = Field(default_factory=dict)
    error: ToolError | None = None
    meta: Meta

    @model_validator(mode="after")
    def _enforce_invariants(self) -> "ContractRunResponse":
        if self.status == Status.NEEDS_REVIEW and not self.needs_human_review:
            raise ValueError("status='needs_review' requires needs_human_review=True")
        if self.needs_human_review:
            non_empty = [r for r in self.review_reasons if isinstance(r, str) and r.strip()]
            if not non_empty:
                raise ValueError("needs_human_review=True requires at least one non-empty review_reason")
        if self.status == Status.ERROR and self.error is None:
            raise ValueError("status='error' requires a non-null error object")
        if self.status != Status.ERROR and self.error is not None:
            raise ValueError("error must be null when status != 'error'")
        if self.status in (Status.SUCCESS, Status.NEEDS_REVIEW):
            ReleaseGuardContractArtifacts.model_validate(self.artifacts)
        return self


def _is_synthetic_metrics(raw_metrics: dict[str, Any]) -> bool:
    return raw_metrics.get("synthetic") is True


def to_internal_request(req: ContractRunRequest) -> tuple[InternalRunRequest, bool]:
    """Validate contract input and translate to internal RunRequest.

    Returns (internal_request, synthetic_metrics_flag).
    Raises pydantic.ValidationError on invalid input.
    """
    typed = ReleaseGuardContractInput.model_validate(req.input)
    synthetic = _is_synthetic_metrics(typed.metrics)

    metrics_payload = MetricsPayload.model_validate(
        {
            "baseline": typed.metrics.get("baseline", {}),
            "canary": typed.metrics.get("canary", {}),
            "interval_seconds": typed.metrics.get("interval_seconds", 60),
        }
    )
    logs_payload = LogsPayload.model_validate(typed.logs) if typed.logs is not None else LogsPayload()
    policy_payload = PolicyConfig.model_validate(typed.policy) if typed.policy is not None else PolicyConfig()

    internal = InternalRunRequest(
        run_id=req.run_id,
        input=ReleaseGuardInput(
            service=typed.service,
            version=typed.version,
            baseline_version=typed.baseline_version,
            diff=typed.diff or "",
            metrics=metrics_payload,
            logs=logs_payload,
            policy=policy_payload,
        ),
    )
    return internal, synthetic


def _resolve_mode_and_model(explanation_source: str) -> tuple[Mode, str | None]:
    if explanation_source == "llm_gemini":
        return Mode.LIVE, os.getenv("GEMINI_MODEL", "gemini-2.0-flash").strip() or "gemini-2.0-flash"
    if explanation_source == "llm_groq":
        return Mode.LIVE, os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip() or "llama-3.3-70b-versatile"
    return Mode.OFFLINE, None


def build_contract_response(
    run_id: str,
    internal_resp: InternalRunResponse,
    latency_ms: float,
    synthetic_metrics: bool = False,
) -> ContractRunResponse:
    """Adapt an internal RunResponse into a contract-conformant RunResponse."""
    verdict = internal_resp.artifacts.verdict
    needs_review = internal_resp.needs_human_review or verdict == Verdict.NEEDS_REVIEW
    review_reasons = [r for r in internal_resp.review_reasons if r and r.strip()]
    if needs_review and not review_reasons:
        review_reasons = [f"ReleaseGuard verdict {verdict.value} requires human review."]

    status = Status.NEEDS_REVIEW if needs_review else Status.SUCCESS
    mode, model_name = _resolve_mode_and_model(internal_resp.report.explanation_source)

    artifacts: dict[str, Any] = {
        "verdict": verdict.value,
        "risk_score": float(internal_resp.artifacts.risk_score),
        "signals": [s.model_dump(mode="json") for s in internal_resp.artifacts.signals],
        "new_error_signatures": [s.signature for s in internal_resp.artifacts.new_error_signatures],
        # Extra fields allowed by contract (`extra="allow"`) for richer UI/debugging
        "new_error_signature_details": [
            s.model_dump(mode="json") for s in internal_resp.artifacts.new_error_signatures
        ],
        "risk_breakdown": dict(internal_resp.artifacts.risk_breakdown),
        "change_risk": internal_resp.artifacts.change_risk.model_dump(mode="json"),
    }

    report = internal_resp.report.model_dump(mode="json")
    if synthetic_metrics:
        report["synthetic_metrics"] = True
        assumptions = list(report.get("assumptions") or [])
        note = "Input metrics were marked synthetic (metrics.synthetic=true)."
        if note not in assumptions:
            assumptions.append(note)
        report["assumptions"] = assumptions

    return ContractRunResponse(
        run_id=run_id,
        tool=Tool.RELEASEGUARD,
        status=status,
        outcome=verdict.value,
        confidence=float(internal_resp.confidence),
        needs_human_review=needs_review,
        review_reasons=review_reasons,
        artifacts=artifacts,
        report=report,
        error=None,
        meta=Meta(
            contract_version=CONTRACT_VERSION,
            tool_version=__version__,
            model=model_name,
            mode=mode,
            latency_ms=round(max(0.0, latency_ms), 2),
        ),
    )


def build_failed_response(
    run_id: str,
    validation_error: ValidationError,
    latency_ms: float,
) -> ContractRunResponse:
    """Return status='failed' for invalid or unsupported input without crashing."""
    sanitized_errors = [
        {
            "loc": ".".join(str(part) for part in err.get("loc", ())),
            "msg": str(err.get("msg", "Invalid value")),
            "type": str(err.get("type", "value_error")),
        }
        for err in validation_error.errors(include_input=False, include_url=False)
    ]
    return ContractRunResponse(
        run_id=run_id,
        tool=Tool.RELEASEGUARD,
        status=Status.FAILED,
        outcome="invalid_input",
        confidence=0.0,
        needs_human_review=False,
        review_reasons=[],
        artifacts={},
        report={
            "summary": "Input payload failed ReleaseGuard contract validation.",
            "validation_errors": sanitized_errors,
        },
        error=None,
        meta=Meta(
            contract_version=CONTRACT_VERSION,
            tool_version=__version__,
            model=None,
            mode=Mode.OFFLINE,
            latency_ms=round(max(0.0, latency_ms), 2),
        ),
    )


def build_error_response(
    run_id: str,
    code: str,
    message: str,
    retryable: bool,
    latency_ms: float,
    mode: Mode = Mode.OFFLINE,
) -> ContractRunResponse:
    """Return status='error' with a sanitized ToolError object."""
    return ContractRunResponse(
        run_id=run_id,
        tool=Tool.RELEASEGUARD,
        status=Status.ERROR,
        outcome="error",
        confidence=0.0,
        needs_human_review=False,
        review_reasons=[],
        artifacts={},
        report={},
        error=ToolError(code=code, message=message, retryable=retryable),
        meta=Meta(
            contract_version=CONTRACT_VERSION,
            tool_version=__version__,
            model=None,
            mode=mode,
            latency_ms=round(max(0.0, latency_ms), 2),
        ),
    )
