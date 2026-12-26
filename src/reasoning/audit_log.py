"""Thread-safe, append-only, hash-chained immutable audit log (JSONL).

Designed for India-compliant local/regional storage (`AUDIT_LOG_PATH`).
Each record chains `prev_hash` -> `event_hash` via SHA-256 so tampering with
historical adjudication or officer override entries is deterministically detectable.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.reasoning.models import AuditEvent

GENESIS_HASH = "0" * 64


def _compute_event_hash(
    audit_id: str,
    claim_id: str,
    actor: str,
    action: str,
    timestamp: str,
    prev_hash: str,
    payload: dict[str, Any],
) -> str:
    canonical = json.dumps(
        {
            "audit_id": audit_id,
            "claim_id": claim_id,
            "actor": actor,
            "action": action,
            "timestamp": timestamp,
            "prev_hash": prev_hash,
            "payload": payload,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class ImmutableAuditLog:
    """Append-only JSONL audit log with SHA-256 hash chaining."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._last_hash: str = self._read_last_hash()

    def _read_last_hash(self) -> str:
        if not self.path.exists():
            return GENESIS_HASH
        last_line = ""
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                last_line = line
        if not last_line:
            return GENESIS_HASH
        try:
            return str(json.loads(last_line).get("event_hash", GENESIS_HASH))
        except ValueError:
            return GENESIS_HASH

    def record(
        self,
        claim_id: str,
        actor: str,
        action: str,
        payload: dict[str, Any],
    ) -> AuditEvent:
        """Append a new immutable event and return it."""
        with self._lock:
            audit_id = f"aud-{uuid.uuid4().hex[:12]}"
            timestamp = datetime.now(timezone.utc).isoformat()
            event_hash = _compute_event_hash(
                audit_id=audit_id,
                claim_id=claim_id,
                actor=actor,
                action=action,
                timestamp=timestamp,
                prev_hash=self._last_hash,
                payload=payload,
            )
            event = AuditEvent(
                audit_id=audit_id,
                claim_id=claim_id,
                actor=actor,
                action=action,
                payload=payload,
                prev_hash=self._last_hash,
                event_hash=event_hash,
                timestamp=timestamp,
            )
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event.to_dict(), sort_keys=True) + "\n")
            self._last_hash = event_hash
            return event

    def read_events(self, claim_id: str | None = None) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        events: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            if claim_id is None or item.get("claim_id") == claim_id:
                events.append(item)
        return events

    def verify_integrity(self) -> tuple[bool, str | None]:
        """Verify the entire SHA-256 hash chain from genesis to tip."""
        if not self.path.exists():
            return True, None
        expected_prev = GENESIS_HASH
        for idx, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                return False, f"Corrupt JSON at line {idx}"
            if ev.get("prev_hash") != expected_prev:
                return False, f"Broken prev_hash link at line {idx} ({ev.get('audit_id')})"
            recomputed = _compute_event_hash(
                audit_id=ev["audit_id"],
                claim_id=ev["claim_id"],
                actor=ev["actor"],
                action=ev["action"],
                timestamp=ev["timestamp"],
                prev_hash=ev["prev_hash"],
                payload=ev["payload"],
            )
            if ev.get("event_hash") != recomputed:
                return False, f"Tampered event_hash at line {idx} ({ev.get('audit_id')})"
            expected_prev = recomputed
        return True, None
