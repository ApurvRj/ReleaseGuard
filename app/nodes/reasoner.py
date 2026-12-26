"""Reasoner node: produces an evidence-cited explanation without changing the verdict.

Hard-rule rollbacks skip LLM calls completely. When LLM_PROVIDER is unset/"none" or
API credentials are unavailable, a deterministic evidence-cited explanation is returned.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from app.models import (
    ChangeRisk,
    ErrorSignature,
    RuleViolation,
    SignalResult,
    Verdict,
)

logger = logging.getLogger(__name__)
PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "reasoner_prompt.txt"


def _load_prompt_template() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def _format_signal_clause(sig: SignalResult) -> str:
    if sig.status == "insufficient_data":
        return f"{sig.name} (insufficient data: baseline={sig.samples_baseline}, canary={sig.samples_canary})"
    delta_str = ""
    if sig.delta_pct is not None:
        delta_str = f"{sig.delta_pct:+.1f}%"
    elif sig.delta is not None:
        delta_str = f"{sig.delta:+.4f}"
    extra = f"; {sig.notes}" if sig.notes else ""
    return (
        f"{sig.name} ({sig.baseline:.4f} -> {sig.canary:.4f}, {delta_str}, "
        f"p={sig.p_value:.4g}, direction={sig.direction}{extra})"
    )


def build_deterministic_explanation(
    verdict: Verdict,
    risk_score: float,
    confidence: float,
    signals: list[SignalResult],
    new_signatures: list[ErrorSignature],
    change_risk: ChangeRisk,
    violations: list[RuleViolation],
    review_reasons: list[str],
    samples_used: int,
) -> tuple[str, list[str]]:
    """Build a crisp, strictly evidence-grounded explanation and list cited signals."""
    cited: list[str] = []

    if violations:
        parts = [f"Verdict: {verdict.value} (hard policy rule triggered; LLM skipped)."]
        for v in violations:
            parts.append(v.message)
            if v.metric and v.metric not in cited:
                cited.append(v.metric)
        parts.append(
            f"Overall risk score is {risk_score:.2f} across {samples_used} minimum paired samples per metric."
        )
        return " ".join(parts), cited

    if verdict == Verdict.NEEDS_REVIEW:
        parts = [f"Verdict: {verdict.value} (confidence {confidence:.2f}, risk score {risk_score:.2f})."]
        if review_reasons:
            parts.append("Reasons for human review: " + " ".join(review_reasons))
        notable = [s for s in signals if s.direction in ("worse", "better") or s.status == "insufficient_data"]
        if notable:
            parts.append("Observed signals: " + "; ".join(_format_signal_clause(s) for s in notable[:4]) + ".")
            cited.extend(s.name for s in notable[:4])
        return " ".join(parts), cited

    worse = [s for s in signals if s.direction == "worse"]
    better = [s for s in signals if s.direction == "better"]
    unchanged = [s for s in signals if s.direction == "unchanged"]

    parts = [
        f"Verdict: {verdict.value} (risk score {risk_score:.2f}, confidence {confidence:.2f}, "
        f"min paired samples {samples_used})."
    ]

    if worse:
        parts.append("Regressing signals: " + "; ".join(_format_signal_clause(s) for s in worse) + ".")
        cited.extend(s.name for s in worse)
    elif unchanged:
        parts.append(
            "No statistically significant regressions detected across "
            + ", ".join(s.name for s in unchanged)
            + "."
        )
        cited.extend(s.name for s in unchanged)

    if better:
        parts.append("Improving signals: " + "; ".join(_format_signal_clause(s) for s in better) + ".")
        for s in better:
            if s.name not in cited:
                cited.append(s.name)

    if new_signatures:
        top = new_signatures[0]
        parts.append(
            f"Logs show {len(new_signatures)} new canary-only error signature(s), "
            f"led by [{top.severity}] '{top.signature}' (count={top.canary_count})."
        )
        if "logs" not in cited:
            cited.append("logs")

    if change_risk.risk_factors:
        parts.append(
            f"Change risk score is {change_risk.score:.2f} ("
            + "; ".join(change_risk.risk_factors)
            + ")."
        )
        if "change_risk" not in cited:
            cited.append("change_risk")

    if verdict == Verdict.PROMOTE:
        parts.append("Advisory recommendation: safe to proceed with staged promotion.")
    elif verdict == Verdict.HOLD:
        parts.append("Advisory recommendation: hold promotion and monitor or inspect before advancing.")
    else:
        parts.append("Advisory recommendation: roll back the canary after human confirmation.")

    return " ".join(parts), cited


def _call_gemini(prompt: str) -> str | None:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    model = os.getenv("GEMINI_MODEL", "gemini-2.0-flash").strip()
    try:
        from google import genai  # type: ignore[import-not-found]

        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(model=model, contents=prompt)
        text = getattr(response, "text", None)
        return text.strip() if text else None
    except Exception as exc:  # pragma: no cover - depends on external API/package
        logger.warning("Gemini explanation call failed, falling back to deterministic: %s", exc)
        return None


def _call_groq(prompt: str) -> str | None:
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return None
    model = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip()
    try:
        from groq import Groq  # type: ignore[import-not-found]

        client = Groq(api_key=api_key)
        completion = client.chat.completions.create(
            model=model,
            temperature=0.0,
            messages=[{"role": "user", "content": prompt}],
        )
        text = completion.choices[0].message.content
        return text.strip() if text else None
    except Exception as exc:  # pragma: no cover - depends on external API/package
        logger.warning("Groq explanation call failed, falling back to deterministic: %s", exc)
        return None


def generate_explanation(
    verdict: Verdict,
    risk_score: float,
    confidence: float,
    signals: list[SignalResult],
    new_signatures: list[ErrorSignature],
    change_risk: ChangeRisk,
    violations: list[RuleViolation],
    review_reasons: list[str],
    samples_used: int,
) -> tuple[str, str, list[str]]:
    """Return (explanation, source, cited_signals).

    Strictly skips any LLM call when hard rules are violated.
    """
    det_text, cited = build_deterministic_explanation(
        verdict=verdict,
        risk_score=risk_score,
        confidence=confidence,
        signals=signals,
        new_signatures=new_signatures,
        change_risk=change_risk,
        violations=violations,
        review_reasons=review_reasons,
        samples_used=samples_used,
    )

    if violations:
        return det_text, "deterministic", cited

    provider = os.getenv("LLM_PROVIDER", "none").strip().lower()
    if provider not in ("gemini", "groq"):
        return det_text, "deterministic", cited

    evidence: dict[str, Any] = {
        "verdict": verdict.value,
        "risk_score": risk_score,
        "confidence": confidence,
        "samples_used": samples_used,
        "review_reasons": review_reasons,
        "signals": [s.model_dump() for s in signals],
        "new_error_signatures": [s.model_dump() for s in new_signatures[:5]],
        "change_risk": change_risk.model_dump(),
    }
    prompt = _load_prompt_template().format(evidence_json=json.dumps(evidence, indent=2))

    llm_text: str | None = None
    source = "deterministic"
    if provider == "gemini":
        llm_text = _call_gemini(prompt)
        if llm_text:
            source = "llm_gemini"
    elif provider == "groq":
        llm_text = _call_groq(prompt)
        if llm_text:
            source = "llm_groq"

    if llm_text:
        return llm_text, source, cited
    return det_text, "deterministic", cited
