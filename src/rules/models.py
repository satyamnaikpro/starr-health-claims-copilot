"""Typed output models for the deterministic policy rules engine."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class CalculationStep:
    """Single auditable arithmetic step in the deterministic rule evaluation."""

    clause: str
    label: str
    before_amount: float
    deduction: float
    after_amount: float
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RuleEvaluation:
    """Deterministic adjudication output with exact clause citations."""

    claim_id: str
    plan_name: str
    decision: str  # "approve" | "partial" | "reject" | "query"
    total_billed: float
    payable_amount: float
    non_payable_deduction: float = 0.0
    room_rent_deduction: float = 0.0
    proportionate_deduction: float = 0.0
    proportionate_ratio: float = 1.0
    cataract_deduction: float = 0.0
    copay_deduction: float = 0.0
    waiting_period_ok: bool = True
    excluded: bool = False
    rules_version: str = "v1"
    claim_type: str = "inpatient"  # "inpatient" | "daycare"
    network: bool | None = None  # True | False | None ("unknown")
    non_network_copay_rate: float = 0.0
    combined_copay_rate: float = 0.0
    policy_clauses: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    calculation_trace: list[CalculationStep] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "calculation_trace": [step.to_dict() for step in self.calculation_trace],
        }
