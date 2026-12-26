"""Typed models for fraud, tampering, and inconsistency detection (Clause 7.4)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class FraudSignal:
    """Single fraud, tampering, or cross-document inconsistency signal."""

    code: str
    severity: str  # "info" | "query" | "reject"
    clause: str
    message: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_CANONICAL_FLAG_MAP: dict[str, str] = {
    "DUPLICATE_BILL_WITHIN_CLAIM": "duplicate_bill",
    "CROSS_CLAIM_REUSED_DOCUMENT": "duplicate_bill",
    "DISCHARGE_BEFORE_ADMISSION": "impossible_dates",
    "BILL_TOTAL_MISMATCH": "total_mismatch",
    "PATIENT_NAME_MISMATCH": "name_age_mismatch",
    "POLICY_NUMBER_MISMATCH": "name_age_mismatch",
    "MULTIPLE_POLICY_NUMBERS": "name_age_mismatch",
}


@dataclass
class FraudReport:
    """Aggregated fraud & consistency report for a single claim."""

    claim_id: str
    recommended_action: str = "none"  # "none" | "query" | "reject"
    signals: list[FraudSignal] = field(default_factory=list)
    policy_clauses: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    @property
    def fraud_flags(self) -> list[str]:
        """Return canonical brief fraud_flags (deduplicated, sorted)."""
        flags: set[str] = set()
        for sig in self.signals:
            if sig.severity in {"query", "reject"}:
                mapped = _CANONICAL_FLAG_MAP.get(sig.code)
                if mapped:
                    flags.add(mapped)
        return sorted(flags)

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "fraud_flags": self.fraud_flags,
            "signals": [s.to_dict() for s in self.signals],
        }
