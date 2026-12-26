"""LangGraph orchestration workflow for ReleaseGuard."""

from __future__ import annotations

from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from app.models import (
    Artifacts,
    ChangeRisk,
    ErrorSignature,
    Report,
    RuleViolation,
    RunRequest,
    RunResponse,
    SignalResult,
    Verdict,
)
from app.nodes.change_analyzer import analyze_change
from app.nodes.logs import analyze_logs
from app.nodes.metrics import analyze_metrics
from app.nodes.reasoner import generate_explanation
from app.nodes.rules import check_hard_rules, evaluate_confidence_and_verdict
from app.nodes.scorer import score_risk


class ReleaseGuardState(TypedDict, total=False):
    request: RunRequest
    change_risk: ChangeRisk
    signals: list[SignalResult]
    samples_used: int
    new_error_signatures: list[ErrorSignature]
    risk_score: float
    risk_breakdown: dict[str, float]
    rule_violations: list[RuleViolation]
    verdict: Verdict
    confidence: float
    needs_human_review: bool
    review_reasons: list[str]
    explanation: str
    explanation_source: str
    cited_signals: list[str]
    response: RunResponse


def _node_change_analyzer(state: ReleaseGuardState) -> dict[str, Any]:
    req = state["request"]
    return {"change_risk": analyze_change(req.input.diff)}


def _node_metrics(state: ReleaseGuardState) -> dict[str, Any]:
    req = state["request"]
    signals, samples_used = analyze_metrics(req.input.metrics, req.input.policy)
    return {"signals": signals, "samples_used": samples_used}


def _node_logs(state: ReleaseGuardState) -> dict[str, Any]:
    req = state["request"]
    new_sigs = analyze_logs(req.input.logs.baseline, req.input.logs.canary)
    return {"new_error_signatures": new_sigs}


def _node_scorer(state: ReleaseGuardState) -> dict[str, Any]:
    req = state["request"]
    risk_score, breakdown = score_risk(
        signals=state["signals"],
        new_signatures=state["new_error_signatures"],
        change_risk=state["change_risk"],
        policy=req.input.policy,
    )
    return {"risk_score": risk_score, "risk_breakdown": breakdown}


def _node_rules(state: ReleaseGuardState) -> dict[str, Any]:
    req = state["request"]
    violations = check_hard_rules(
        signals=state["signals"],
        new_signatures=state["new_error_signatures"],
        policy=req.input.policy,
    )
    verdict, confidence, needs_review, reasons = evaluate_confidence_and_verdict(
        signals=state["signals"],
        new_signatures=state["new_error_signatures"],
        change_risk=state["change_risk"],
        risk_score=state["risk_score"],
        violations=violations,
        policy=req.input.policy,
    )
    return {
        "rule_violations": violations,
        "verdict": verdict,
        "confidence": confidence,
        "needs_human_review": needs_review,
        "review_reasons": reasons,
    }


def _node_reasoner(state: ReleaseGuardState) -> dict[str, Any]:
    explanation, source, cited = generate_explanation(
        verdict=state["verdict"],
        risk_score=state["risk_score"],
        confidence=state["confidence"],
        signals=state["signals"],
        new_signatures=state["new_error_signatures"],
        change_risk=state["change_risk"],
        violations=state["rule_violations"],
        review_reasons=state["review_reasons"],
        samples_used=state["samples_used"],
    )
    return {
        "explanation": explanation,
        "explanation_source": source,
        "cited_signals": cited,
    }


def _node_assemble_report(state: ReleaseGuardState) -> dict[str, Any]:
    req = state["request"]
    assumptions = [
        "Advisory only: ReleaseGuard does not trigger automated rollbacks.",
        "Assumes baseline and canary served comparable traffic over the evaluation window.",
        f"Statistical tests use alpha={req.input.policy.alpha} and min_samples={req.input.policy.min_samples}.",
    ]
    if req.input.metrics.interval_seconds:
        assumptions.append(
            f"Metric points sampled every {req.input.metrics.interval_seconds} seconds."
        )

    violations = state["rule_violations"]
    response = RunResponse(
        run_id=req.run_id,
        confidence=state["confidence"],
        needs_human_review=state["needs_human_review"],
        review_reasons=state["review_reasons"],
        artifacts=Artifacts(
            verdict=state["verdict"],
            risk_score=state["risk_score"],
            risk_breakdown=state["risk_breakdown"],
            signals=state["signals"],
            new_error_signatures=state["new_error_signatures"],
            change_risk=state["change_risk"],
        ),
        report=Report(
            explanation=state["explanation"],
            explanation_source=state["explanation_source"],  # type: ignore[arg-type]
            rules_triggered=[v.rule_id for v in violations],
            rule_violations=violations,
            samples_used=state["samples_used"],
            assumptions=assumptions,
            cited_signals=state["cited_signals"],
        ),
    )
    return {"response": response}


def _route_after_rules(state: ReleaseGuardState) -> str:
    """Hard-rule violations bypass the LLM reasoner node and assemble report directly."""
    if state.get("rule_violations"):
        return "hard_rule_report"
    return "reasoner"


def _node_hard_rule_report(state: ReleaseGuardState) -> dict[str, Any]:
    # Always deterministic for hard-rule violations; never touches LLM.
    explanation, source, cited = generate_explanation(
        verdict=state["verdict"],
        risk_score=state["risk_score"],
        confidence=state["confidence"],
        signals=state["signals"],
        new_signatures=state["new_error_signatures"],
        change_risk=state["change_risk"],
        violations=state["rule_violations"],
        review_reasons=state["review_reasons"],
        samples_used=state["samples_used"],
    )
    return {
        "explanation": explanation,
        "explanation_source": source,
        "cited_signals": cited,
    }


def build_graph():
    """Compile and return the ReleaseGuard LangGraph workflow."""
    graph = StateGraph(ReleaseGuardState)

    graph.add_node("change_analyzer", _node_change_analyzer)
    graph.add_node("metrics", _node_metrics)
    graph.add_node("logs", _node_logs)
    graph.add_node("scorer", _node_scorer)
    graph.add_node("rules", _node_rules)
    graph.add_node("reasoner", _node_reasoner)
    graph.add_node("hard_rule_report", _node_hard_rule_report)
    graph.add_node("assemble_report", _node_assemble_report)

    # Fan-out analysis nodes in parallel from START.
    graph.add_edge(START, "change_analyzer")
    graph.add_edge(START, "metrics")
    graph.add_edge(START, "logs")

    # Join into risk scorer.
    graph.add_edge("change_analyzer", "scorer")
    graph.add_edge("metrics", "scorer")
    graph.add_edge("logs", "scorer")

    graph.add_edge("scorer", "rules")

    # Branch: hard rules skip LLM reasoner completely.
    graph.add_conditional_edges(
        "rules",
        _route_after_rules,
        {
            "hard_rule_report": "hard_rule_report",
            "reasoner": "reasoner",
        },
    )
    graph.add_edge("hard_rule_report", "assemble_report")
    graph.add_edge("reasoner", "assemble_report")
    graph.add_edge("assemble_report", END)

    return graph.compile()


_COMPILED_GRAPH = None


def get_graph():
    global _COMPILED_GRAPH
    if _COMPILED_GRAPH is None:
        _COMPILED_GRAPH = build_graph()
    return _COMPILED_GRAPH


def run_release_guard(request: RunRequest) -> RunResponse:
    """Execute the full ReleaseGuard workflow on a validated RunRequest."""
    graph = get_graph()
    final_state = graph.invoke({"request": request})
    return final_state["response"]
