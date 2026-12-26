"""Log analyzer node: normalizes log lines and detects new error signatures in canary."""

from __future__ import annotations

import re
from collections import Counter

from app.models import ErrorSignature

# Strip volatile tokens so repeated occurrences cluster into one signature.
_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?")
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_HEX_RE = re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE)
_IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b")
_REQ_ID_RE = re.compile(
    r"\b((?:req|request|trace|span|corr|order|user)(?:[_-]?id)?|id)[_=:\s]+[A-Za-z0-9-]{4,}\b",
    re.IGNORECASE,
)
_LONG_NUM_RE = re.compile(r"\b\d{2,}\b")
_WHITESPACE_RE = re.compile(r"\s+")

_ERROR_LEVEL_RE = re.compile(r"\b(ERROR|FATAL|CRITICAL|PANIC|EXCEPTION|TRACEBACK|ERR|WARN|WARNING)\b", re.IGNORECASE)
_HIGH_SEVERITY_RE = re.compile(
    r"\b(FATAL|PANIC|CRITICAL|OOM|OutOfMemoryError|Segmentation fault|SIGSEGV|Deadlock|DataCorruption|ConnectionPoolExhausted)\b",
    re.IGNORECASE,
)
_MEDIUM_SEVERITY_RE = re.compile(
    r"\b(ERROR|Exception|Traceback|Timeout|Refused|Failed|500|502|503|504|KeyError|TypeError|NullPointerException|AttributeError|ValueError)\b",
    re.IGNORECASE,
)


def is_error_like(line: str) -> bool:
    return bool(_ERROR_LEVEL_RE.search(line) or _HIGH_SEVERITY_RE.search(line) or _MEDIUM_SEVERITY_RE.search(line))


def normalize_log_line(line: str) -> str:
    """Replace timestamps, IDs, IPs, hex pointers, and numbers with placeholders."""
    s = line.strip()
    s = _ISO_TS_RE.sub("<TS>", s)
    s = _UUID_RE.sub("<UUID>", s)
    s = _HEX_RE.sub("<HEX>", s)
    s = _IP_RE.sub("<IP>", s)
    s = _REQ_ID_RE.sub(r"\1=<ID>", s)
    s = _LONG_NUM_RE.sub("<NUM>", s)
    s = _WHITESPACE_RE.sub(" ", s)
    return s.strip()


def classify_severity(line: str) -> str:
    if _HIGH_SEVERITY_RE.search(line):
        return "high"
    if _MEDIUM_SEVERITY_RE.search(line):
        return "medium"
    return "low"


def analyze_logs(baseline_logs: list[str], canary_logs: list[str]) -> list[ErrorSignature]:
    """Return error signatures present in canary logs that never appeared in baseline logs."""
    baseline_counts: Counter[str] = Counter()
    for line in baseline_logs:
        if is_error_like(line):
            baseline_counts[normalize_log_line(line)] += 1

    canary_counts: Counter[str] = Counter()
    sample_lines: dict[str, str] = {}
    for line in canary_logs:
        if is_error_like(line):
            sig = normalize_log_line(line)
            canary_counts[sig] += 1
            sample_lines.setdefault(sig, line.strip())

    new_sigs: list[ErrorSignature] = []
    severity_rank = {"high": 0, "medium": 1, "low": 2}
    for sig, count in canary_counts.items():
        if baseline_counts[sig] == 0:
            sev = classify_severity(sample_lines[sig])
            new_sigs.append(
                ErrorSignature(
                    signature=sig,
                    canary_count=count,
                    baseline_count=0,
                    severity=sev,  # type: ignore[arg-type]
                    sample_line=sample_lines[sig],
                )
            )

    new_sigs.sort(key=lambda x: (severity_rank[x.severity], -x.canary_count, x.signature))
    return new_sigs
