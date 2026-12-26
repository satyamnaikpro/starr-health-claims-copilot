"""Optional PostgreSQL persistence store for Vercel / production deployments.

Activates automatically when `DATABASE_URL` starts with `postgres://` or
`postgresql://` and `psycopg` is installed. Otherwise degrades cleanly to no-op
so local/SQLite/serverless file-based storage continues working without errors.

Intended for India-region PostgreSQL (e.g. Supabase Mumbai `ap-south-1`).
"""

from __future__ import annotations

import json
import os
from typing import Any


def _is_postgres_url(url: str) -> bool:
    u = (url or "").strip().lower()
    return u.startswith("postgres://") or u.startswith("postgresql://")


class PostgresStore:
    """Thin, zero-crash wrapper over PostgreSQL for audit_events & eval_jobs."""

    def __init__(self, database_url: str | None = None) -> None:
        self.database_url = (database_url if database_url is not None else os.getenv("DATABASE_URL", "")).strip()
        self.enabled = False
        self.error: str | None = None
        self._psycopg: Any = None

        if not _is_postgres_url(self.database_url):
            return
        try:
            import psycopg  # type: ignore[import-not-found]

            self._psycopg = psycopg
            self.ensure_schema()
            self.enabled = True
        except ImportError:
            self.error = "psycopg package not installed; using file-based fallback"
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)

    def _connect(self) -> Any:
        return self._psycopg.connect(self.database_url, connect_timeout=5)

    def ensure_schema(self) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS audit_events (
                        audit_id TEXT PRIMARY KEY,
                        claim_id TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        action TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        prev_hash TEXT NOT NULL,
                        event_hash TEXT NOT NULL,
                        timestamp TEXT NOT NULL
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS eval_jobs (
                        claim_id TEXT PRIMARY KEY,
                        status TEXT NOT NULL,
                        result_json TEXT,
                        error TEXT,
                        updated_at TIMESTAMPTZ DEFAULT NOW()
                    );
                    """
                )
            conn.commit()

    def save_audit_event(self, event_dict: dict[str, Any]) -> None:
        if not self.enabled:
            return
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO audit_events
                            (audit_id, claim_id, actor, action, payload_json, prev_hash, event_hash, timestamp)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (audit_id) DO NOTHING
                        """,
                        (
                            event_dict["audit_id"],
                            event_dict["claim_id"],
                            event_dict["actor"],
                            event_dict["action"],
                            json.dumps(event_dict.get("payload", {})),
                            event_dict["prev_hash"],
                            event_dict["event_hash"],
                            event_dict["timestamp"],
                        ),
                    )
                conn.commit()
        except Exception:  # noqa: BLE001
            return

    def read_audit_events(self, claim_id: str | None = None) -> list[dict[str, Any]]:
        if not self.enabled:
            return []
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    if claim_id:
                        cur.execute(
                            "SELECT audit_id, claim_id, actor, action, payload_json, prev_hash, event_hash, timestamp "
                            "FROM audit_events WHERE claim_id = %s ORDER BY timestamp ASC",
                            (claim_id,),
                        )
                    else:
                        cur.execute(
                            "SELECT audit_id, claim_id, actor, action, payload_json, prev_hash, event_hash, timestamp "
                            "FROM audit_events ORDER BY timestamp ASC"
                        )
                    rows = cur.fetchall()
            return [
                {
                    "audit_id": r[0],
                    "claim_id": r[1],
                    "actor": r[2],
                    "action": r[3],
                    "payload": json.loads(r[4]),
                    "prev_hash": r[5],
                    "event_hash": r[6],
                    "timestamp": r[7],
                }
                for r in rows
            ]
        except Exception:  # noqa: BLE001
            return []

    def save_eval_job(self, claim_id: str, job: dict[str, Any]) -> None:
        if not self.enabled:
            return
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO eval_jobs (claim_id, status, result_json, error, updated_at)
                        VALUES (%s, %s, %s, %s, NOW())
                        ON CONFLICT (claim_id) DO UPDATE SET
                            status = EXCLUDED.status,
                            result_json = EXCLUDED.result_json,
                            error = EXCLUDED.error,
                            updated_at = NOW()
                        """,
                        (
                            claim_id,
                            job.get("status", "queued"),
                            json.dumps(job["result"]) if job.get("result") is not None else None,
                            job.get("error"),
                        ),
                    )
                conn.commit()
        except Exception:  # noqa: BLE001
            return

    def load_eval_job(self, claim_id: str) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT claim_id, status, result_json, error FROM eval_jobs WHERE claim_id = %s",
                        (claim_id,),
                    )
                    row = cur.fetchone()
            if not row:
                return None
            return {
                "claim_id": row[0],
                "status": row[1],
                "result": json.loads(row[2]) if row[2] else None,
                "error": row[3],
            }
        except Exception:  # noqa: BLE001
            return None
