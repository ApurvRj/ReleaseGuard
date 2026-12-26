"""Audit record storage supporting PostgreSQL (via psycopg) and local SQLite."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Protocol

from app.models import AuditRecord, RunRequest, RunResponse

logger = logging.getLogger(__name__)


class AuditStore(Protocol):
    def save(self, request: RunRequest, response: RunResponse) -> AuditRecord: ...
    def get(self, run_id: str) -> AuditRecord | None: ...
    def list_recent(self, limit: int = 50) -> list[AuditRecord]: ...


class SQLiteAuditStore:
    def __init__(self, db_path: str = "releaseguard_audit.db") -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_records (
                    run_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    service TEXT NOT NULL,
                    version TEXT NOT NULL,
                    baseline_version TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    risk_score REAL NOT NULL,
                    confidence REAL NOT NULL,
                    needs_human_review INTEGER NOT NULL,
                    rules_triggered TEXT NOT NULL,
                    response_json TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def save(self, request: RunRequest, response: RunResponse) -> AuditRecord:
        record = AuditRecord(
            run_id=response.run_id,
            service=request.input.service,
            version=request.input.version,
            baseline_version=request.input.baseline_version,
            verdict=response.artifacts.verdict,
            risk_score=response.artifacts.risk_score,
            confidence=response.confidence,
            needs_human_review=response.needs_human_review,
            rules_triggered=response.report.rules_triggered,
            response=response.model_dump(mode="json"),
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO audit_records (
                    run_id, created_at, service, version, baseline_version,
                    verdict, risk_score, confidence, needs_human_review,
                    rules_triggered, response_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.run_id,
                    record.created_at,
                    record.service,
                    record.version,
                    record.baseline_version,
                    record.verdict.value,
                    record.risk_score,
                    record.confidence,
                    int(record.needs_human_review),
                    json.dumps(record.rules_triggered),
                    json.dumps(record.response),
                ),
            )
            conn.commit()
        return record

    def _row_to_record(self, row: sqlite3.Row) -> AuditRecord:
        return AuditRecord(
            run_id=row["run_id"],
            created_at=row["created_at"],
            service=row["service"],
            version=row["version"],
            baseline_version=row["baseline_version"],
            verdict=row["verdict"],
            risk_score=row["risk_score"],
            confidence=row["confidence"],
            needs_human_review=bool(row["needs_human_review"]),
            rules_triggered=json.loads(row["rules_triggered"]),
            response=json.loads(row["response_json"]),
        )

    def get(self, run_id: str) -> AuditRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM audit_records WHERE run_id = ?", (run_id,)
            ).fetchone()
        return self._row_to_record(row) if row else None

    def list_recent(self, limit: int = 50) -> list[AuditRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_records ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._row_to_record(r) for r in rows]


class PostgresAuditStore:  # pragma: no cover - requires live Postgres + psycopg
    def __init__(self, dsn: str) -> None:
        import psycopg  # type: ignore[import-not-found]

        self._psycopg = psycopg
        self.dsn = dsn
        self._init_schema()

    def _init_schema(self) -> None:
        with self._psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS audit_records (
                        run_id TEXT PRIMARY KEY,
                        created_at TIMESTAMPTZ NOT NULL,
                        service TEXT NOT NULL,
                        version TEXT NOT NULL,
                        baseline_version TEXT NOT NULL,
                        verdict TEXT NOT NULL,
                        risk_score DOUBLE PRECISION NOT NULL,
                        confidence DOUBLE PRECISION NOT NULL,
                        needs_human_review BOOLEAN NOT NULL,
                        rules_triggered JSONB NOT NULL,
                        response_json JSONB NOT NULL
                    )
                    """
                )
            conn.commit()

    def save(self, request: RunRequest, response: RunResponse) -> AuditRecord:
        record = AuditRecord(
            run_id=response.run_id,
            service=request.input.service,
            version=request.input.version,
            baseline_version=request.input.baseline_version,
            verdict=response.artifacts.verdict,
            risk_score=response.artifacts.risk_score,
            confidence=response.confidence,
            needs_human_review=response.needs_human_review,
            rules_triggered=response.report.rules_triggered,
            response=response.model_dump(mode="json"),
        )
        with self._psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO audit_records (
                        run_id, created_at, service, version, baseline_version,
                        verdict, risk_score, confidence, needs_human_review,
                        rules_triggered, response_json
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
                    ON CONFLICT (run_id) DO UPDATE SET
                        verdict = EXCLUDED.verdict,
                        risk_score = EXCLUDED.risk_score,
                        confidence = EXCLUDED.confidence,
                        needs_human_review = EXCLUDED.needs_human_review,
                        rules_triggered = EXCLUDED.rules_triggered,
                        response_json = EXCLUDED.response_json
                    """,
                    (
                        record.run_id,
                        record.created_at,
                        record.service,
                        record.version,
                        record.baseline_version,
                        record.verdict.value,
                        record.risk_score,
                        record.confidence,
                        record.needs_human_review,
                        json.dumps(record.rules_triggered),
                        json.dumps(record.response),
                    ),
                )
            conn.commit()
        return record

    def get(self, run_id: str) -> AuditRecord | None:
        with self._psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT run_id, created_at, service, version, baseline_version,
                           verdict, risk_score, confidence, needs_human_review,
                           rules_triggered, response_json
                    FROM audit_records WHERE run_id = %s
                    """,
                    (run_id,),
                )
                row = cur.fetchone()
        if not row:
            return None
        return AuditRecord(
            run_id=row[0],
            created_at=str(row[1]),
            service=row[2],
            version=row[3],
            baseline_version=row[4],
            verdict=row[5],
            risk_score=row[6],
            confidence=row[7],
            needs_human_review=bool(row[8]),
            rules_triggered=row[9] if isinstance(row[9], list) else json.loads(row[9]),
            response=row[10] if isinstance(row[10], dict) else json.loads(row[10]),
        )

    def list_recent(self, limit: int = 50) -> list[AuditRecord]:
        with self._psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT run_id, created_at, service, version, baseline_version,
                           verdict, risk_score, confidence, needs_human_review,
                           rules_triggered, response_json
                    FROM audit_records ORDER BY created_at DESC LIMIT %s
                    """,
                    (limit,),
                )
                rows = cur.fetchall()
        return [
            AuditRecord(
                run_id=r[0],
                created_at=str(r[1]),
                service=r[2],
                version=r[3],
                baseline_version=r[4],
                verdict=r[5],
                risk_score=r[6],
                confidence=r[7],
                needs_human_review=bool(r[8]),
                rules_triggered=r[9] if isinstance(r[9], list) else json.loads(r[9]),
                response=r[10] if isinstance(r[10], dict) else json.loads(r[10]),
            )
            for r in rows
        ]


def build_audit_store(database_url: str | None = None) -> AuditStore:
    default_db = "/tmp/releaseguard_audit.db" if os.getenv("VERCEL") else "releaseguard_audit.db"
    url = (database_url or os.getenv("DATABASE_URL") or f"sqlite:///{default_db}").strip()
    if url.startswith(("postgres://", "postgresql://")):
        return PostgresAuditStore(url)
    if url.startswith("sqlite:///"):
        path = url[len("sqlite:///"):]
        if os.getenv("VERCEL") and path != ":memory:" and not path.startswith("/tmp/"):
            logger.warning("Read-only filesystem on Vercel; redirecting SQLite audit DB to /tmp/releaseguard_audit.db.")
            path = "/tmp/releaseguard_audit.db"
        return SQLiteAuditStore(path)
    if url.startswith("sqlite://"):
        return SQLiteAuditStore(url[len("sqlite://"):])
    logger.warning("Unrecognized DATABASE_URL scheme; defaulting to SQLite file.")
    return SQLiteAuditStore(default_db)
