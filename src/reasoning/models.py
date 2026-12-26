"""Typed models for adjudication synthesis and immutable audit logging."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class AdjudicationResult:
    """Final clause-cited adjudication output for a claim."""

    claim_id: str
    decision: str  # "approve" | "partial" | "reject" | "query"
    payable_amount: float
    total_billed: float
    policy_clauses: list[str]
    reason: str
    audit_id: str
    generated_by: str = "deterministic_template"  # "deterministic_template" | "llm_grounded"
    guardrail_passed: bool = True
    rules_version: str = "v1"
    claim_type: str = "inpatient"
    network: bool | None = None
    fraud_flags: list[str] = field(default_factory=list)
    calculation_trace: list[dict[str, Any]] = field(default_factory=list)
    fraud_signals: list[dict[str, Any]] = field(default_factory=list)
    timestamp: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AuditEvent:
    """Single hash-chained immutable event in the audit log."""

    audit_id: str
    claim_id: str
    actor: str
    action: str  # "adjudication_completed" | "officer_override" | "soap_fetch" | "extraction_edit"
    payload: dict[str, Any]
    prev_hash: str
    event_hash: str
    timestamp: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
