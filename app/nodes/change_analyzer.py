"""Change analyzer node: inspects git diffs or PR summaries for deployment risk."""

from __future__ import annotations

import re

from app.models import ChangeRisk

CONFIG_PATTERNS = (
    r"\.ya?ml$",
    r"\.toml$",
    r"\.ini$",
    r"\.env",
    r"config/",
    r"settings\.py$",
    r"helm/",
    r"k8s/",
    r"kubernetes/",
    r"terraform/",
    r"\.tf$",
    r"Dockerfile",
    r"docker-compose",
    r"nginx",
    r"\.conf$",
)

DB_MIGRATION_PATTERNS = (
    r"migration[s]?/",
    r"alembic/",
    r"flyway/",
    r"liquibase/",
    r"prisma/migrations/",
    r"\.sql$",
    r"schema\.",
)

DEPENDENCY_PATTERNS = (
    r"requirements.*\.txt$",
    r"pyproject\.toml$",
    r"poetry\.lock$",
    r"uv\.lock$",
    r"package\.json$",
    r"package-lock\.json$",
    r"yarn\.lock$",
    r"pnpm-lock\.yaml$",
    r"go\.mod$",
    r"go\.sum$",
    r"Cargo\.toml$",
    r"Cargo\.lock$",
    r"pom\.xml$",
    r"build\.gradle",
)

AUTH_SECURITY_PATTERNS = (
    r"auth",
    r"oauth",
    r"jwt",
    r"token",
    r"rbac",
    r"permission",
    r"security",
    r"crypto",
    r"secret",
    r"payment",
    r"billing",
    r"checkout",
)

TEST_PATTERNS = (
    r"(^|/)tests?/",
    r"(^|/)__tests__/",
    r"_test\.(py|go|js|ts|tsx)$",
    r"test_.*\.py$",
    r"\.(spec|test)\.(js|ts|tsx|jsx)$",
)

DIFF_FILE_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$", re.MULTILINE)
PLUS_FILE_RE = re.compile(r"^\+\+\+ b/(.+?)$", re.MULTILINE)


def _matches_any(path: str, patterns: tuple[str, ...]) -> bool:
    return any(re.search(pat, path, re.IGNORECASE) for pat in patterns)


def analyze_change(diff: str) -> ChangeRisk:
    """Analyze a unified git diff or PR summary text and score static change risk."""
    if not diff or not diff.strip():
        return ChangeRisk()

    touched_files: list[str] = []
    for match in DIFF_FILE_RE.finditer(diff):
        path = match.group(2)
        if path not in touched_files:
            touched_files.append(path)

    if not touched_files:
        for match in PLUS_FILE_RE.finditer(diff):
            path = match.group(1)
            if path != "/dev/null" and path not in touched_files:
                touched_files.append(path)

    # Count added/deleted lines in unified diff format.
    lines_added = 0
    lines_deleted = 0
    for line in diff.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            lines_added += 1
        elif line.startswith("-") and not line.startswith("---"):
            lines_deleted += 1

    # Fallback keyword inspection for plain-text PR summaries when no diff headers exist.
    lower_text = diff.lower()
    is_summary_only = not touched_files

    touches_config = any(_matches_any(f, CONFIG_PATTERNS) for f in touched_files)
    touches_db = any(_matches_any(f, DB_MIGRATION_PATTERNS) for f in touched_files)
    touches_deps = any(_matches_any(f, DEPENDENCY_PATTERNS) for f in touched_files)
    touches_auth = any(_matches_any(f, AUTH_SECURITY_PATTERNS) for f in touched_files)
    touches_tests = any(_matches_any(f, TEST_PATTERNS) for f in touched_files)

    if is_summary_only:
        touches_config = any(
            k in lower_text for k in ("config", "env var", "terraform", "helm", "kubernetes", "yaml", "timeout", "flag")
        )
        touches_db = any(
            k in lower_text for k in ("migration", "alter table", "drop column", "schema change", "database migration", "alembic", "flyway")
        )
        touches_deps = any(
            k in lower_text for k in ("dependency", "upgrade", "bump ", "package.json", "requirements.txt", "library update")
        )
        touches_auth = any(
            k in lower_text for k in ("auth", "oauth", "jwt", "permission", "rbac", "security", "crypto")
        )
        touches_tests = any(k in lower_text for k in ("added test", "updated test", "unit test", "integration test"))

    # Also catch destructive SQL keywords directly in diff additions.
    if re.search(r"^\+.*\b(ALTER\s+TABLE|DROP\s+TABLE|DROP\s+COLUMN|CREATE\s+INDEX|TRUNCATE)\b", diff, re.IGNORECASE | re.MULTILINE):
        touches_db = True

    code_files = [
        f for f in touched_files
        if not _matches_any(f, TEST_PATTERNS)
        and not f.lower().endswith((".md", ".rst", ".txt"))
    ]
    has_code_without_tests = bool(code_files) and not touches_tests

    # Transparent additive risk score clamped to [0, 1].
    score = 0.0
    risk_factors: list[str] = []

    files_changed = len(touched_files)
    total_churn = lines_added + lines_deleted

    if touches_db:
        score += 0.35
        risk_factors.append("Touches database migration or schema")
    if touches_config:
        score += 0.25
        risk_factors.append("Touches runtime/infrastructure configuration")
    if touches_deps:
        score += 0.15
        risk_factors.append("Modifies dependencies")
    if touches_auth:
        score += 0.15
        risk_factors.append("Touches auth, security, or billing-sensitive path")
    if has_code_without_tests:
        score += 0.12
        risk_factors.append("Code changed without accompanying test updates")
    if total_churn >= 300:
        score += 0.15
        risk_factors.append(f"Large diff ({total_churn} lines changed)")
    elif total_churn >= 100:
        score += 0.07
        risk_factors.append(f"Moderate diff ({total_churn} lines changed)")
    if files_changed >= 10:
        score += 0.10
        risk_factors.append(f"Wide blast radius ({files_changed} files changed)")

    score = min(1.0, round(score, 4))

    return ChangeRisk(
        files_changed=files_changed,
        lines_added=lines_added,
        lines_deleted=lines_deleted,
        touches_config=touches_config,
        touches_db_migration=touches_db,
        touches_dependencies=touches_deps,
        touches_auth_or_security=touches_auth,
        touches_tests=touches_tests,
        has_code_without_tests=has_code_without_tests,
        touched_files=touched_files,
        score=score,
        risk_factors=risk_factors,
    )
