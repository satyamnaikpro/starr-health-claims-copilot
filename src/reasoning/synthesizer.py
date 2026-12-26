"""Grounded reasoning synthesizer with strict deterministic guardrails.

Zero LLM arithmetic: the LLM (when plugged in) may ONLY rephrase the
human-readable explanation. A deterministic validator checks that:
- `decision` and `payable_amount` remain locked to deterministic outputs.
- Every required policy clause number appears in the explanation.
If the LLM violates any guardrail, we fall back automatically to the
deterministic template explanation.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Protocol

from src.fraud.models import FraudReport
from src.reasoning.models import AdjudicationResult
from src.rules.models import RuleEvaluation


class ReasonLLMProvider(Protocol):
    """Optional pluggable LLM prose generator grounded in deterministic facts."""

    def generate_reason(self, facts: dict[str, Any]) -> str: ...


def resolve_decision_and_amount(
    rule_eval: RuleEvaluation,
    fraud_report: FraudReport,
) -> tuple[str, float, list[str], list[str]]:
    """Combine deterministic rule evaluation + fraud signals into canonical outputs."""
    clauses = sorted(set(rule_eval.policy_clauses) | set(fraud_report.policy_clauses))
    reasons: list[str] = []

    if fraud_report.recommended_action == "reject":
        reasons.extend(fraud_report.reasons)
        return "reject", 0.0, clauses, reasons

    if fraud_report.recommended_action == "query":
        reasons.extend(fraud_report.reasons)
        reasons.extend(rule_eval.reasons)
        return "query", rule_eval.payable_amount, clauses, reasons

    reasons.extend(rule_eval.reasons)
    return rule_eval.decision, rule_eval.payable_amount, clauses, reasons


def _deterministic_reason(reasons: list[str]) -> str:
    deduped = list(dict.fromkeys(r.strip() for r in reasons if r and r.strip()))
    return "; ".join(deduped) if deduped else "Payable as per policy"


def _validate_llm_reason(llm_text: str, required_clauses: list[str]) -> bool:
    if not llm_text or not llm_text.strip():
        return False
    # Every triggered clause must be cited verbatim in the LLM explanation.
    for clause in required_clauses:
        if clause not in llm_text:
            return False
    return True


def synthesize_adjudication(
    rule_eval: RuleEvaluation,
    fraud_report: FraudReport,
    audit_id: str,
    llm_provider: ReasonLLMProvider | None = None,
) -> AdjudicationResult:
    """Synthesize final AdjudicationResult with strict zero-LLM-math guardrails."""
    decision, payable, clauses, reasons = resolve_decision_and_amount(rule_eval, fraud_report)
    fallback_reason = _deterministic_reason(reasons)

    generated_by = "deterministic_template"
    guardrail_passed = True
    final_reason = fallback_reason

    if llm_provider is not None:
        facts = {
            "claim_id": rule_eval.claim_id,
            "plan_name": rule_eval.plan_name,
            "decision": decision,
            "total_billed": rule_eval.total_billed,
            "payable_amount": payable,
            "policy_clauses": clauses,
            "calculation_trace": [s.to_dict() for s in rule_eval.calculation_trace],
            "fraud_signals": [s.to_dict() for s in fraud_report.signals if s.severity in {"query", "reject"}],
            "deterministic_summary": fallback_reason,
        }
        try:
            candidate = llm_provider.generate_reason(facts)
            if _validate_llm_reason(candidate, clauses):
                final_reason = candidate.strip()
                generated_by = "llm_grounded"
            else:
                guardrail_passed = False
        except Exception:  # noqa: BLE001
            guardrail_passed = False

    return AdjudicationResult(
        claim_id=rule_eval.claim_id,
        decision=decision,
        payable_amount=payable,
        total_billed=rule_eval.total_billed,
        policy_clauses=clauses,
        reason=final_reason,
        audit_id=audit_id,
        generated_by=generated_by,
        guardrail_passed=guardrail_passed,
        rules_version=rule_eval.rules_version,
        claim_type=rule_eval.claim_type,
        network=rule_eval.network,
        fraud_flags=fraud_report.fraud_flags,
        calculation_trace=[s.to_dict() for s in rule_eval.calculation_trace],
        fraud_signals=[s.to_dict() for s in fraud_report.signals],
        timestamp=datetime.now(timezone.utc).isoformat(),
    )
