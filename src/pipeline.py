"""End-to-end Starr Health Claims Copilot adjudication pipeline.

Orchestrates:
1. SOAP Core System lookup (member plan, age, SI, first policy start date).
2. Deterministic Policy Rules Engine (zero LLM math, exact clauses).
3. Fraud & Inconsistency Detection (Clause 7.4).
4. Grounded Reasoning Synthesizer (with deterministic fallback guardrail).
5. Immutable hash-chained Audit Log (including officer overrides).
"""

from __future__ import annotations

from src.adapters.soap.client import SOAPClient
from src.adapters.soap.models import MemberProfile
from src.fraud import CrossClaimIndex, detect_fraud_and_inconsistencies
from src.ingestion.models import ExtractedClaimData
from src.reasoning import (
    AdjudicationResult,
    AuditEvent,
    ImmutableAuditLog,
    ReasonLLMProvider,
    synthesize_adjudication,
)
from src.rules import evaluate_claim_rules


class ClaimsCopilotPipeline:
    """Modular end-to-end adjudication pipeline."""

    def __init__(
        self,
        soap_client: SOAPClient,
        audit_log: ImmutableAuditLog,
        cross_claim_index: CrossClaimIndex | None = None,
        llm_provider: ReasonLLMProvider | None = None,
    ) -> None:
        self.soap_client = soap_client
        self.audit_log = audit_log
        self.cross_claim_index = cross_claim_index or CrossClaimIndex()
        self.llm_provider = llm_provider

    def adjudicate(
        self,
        claim: ExtractedClaimData,
        member: MemberProfile | None = None,
        actor: str = "system:pipeline",
        cataract_eyes: int = 1,
        rules_version: str | None = None,
    ) -> AdjudicationResult:
        """Run deterministic rules + fraud checks + grounded reasoning + audit log."""
        if member is None:
            if not claim.policy_number:
                raise ValueError(f"Claim {claim.claim_id} is missing policy_number for SOAP lookup")
            member = self.soap_client.get_member_details(claim.policy_number)

        rule_eval = evaluate_claim_rules(
            claim, member, cataract_eyes=cataract_eyes, rules_version=rules_version
        )
        fraud_report = detect_fraud_and_inconsistencies(
            claim, member=member, cross_claim_index=self.cross_claim_index
        )

        prelim = synthesize_adjudication(
            rule_eval=rule_eval,
            fraud_report=fraud_report,
            audit_id="pending",
            llm_provider=self.llm_provider,
        )
        event = self.audit_log.record(
            claim_id=claim.claim_id,
            actor=actor,
            action="adjudication_completed",
            payload={
                "member_snapshot": member.to_dict(),
                "decision": prelim.decision,
                "payable_amount": prelim.payable_amount,
                "policy_clauses": prelim.policy_clauses,
                "reason": prelim.reason,
                "rules_version": prelim.rules_version,
                "claim_type": prelim.claim_type,
                "network": prelim.network,
                "generated_by": prelim.generated_by,
                "guardrail_passed": prelim.guardrail_passed,
                "duplicate_page_ids": claim.duplicate_page_ids,
            },
        )
        prelim.audit_id = event.audit_id
        return prelim

    def record_officer_override(
        self,
        claim_id: str,
        officer_id: str,
        previous_decision: str,
        previous_payable: float,
        new_decision: str,
        new_payable: float,
        note: str,
        policy_clauses: list[str],
    ) -> AuditEvent:
        """Record an auditable officer override without overwriting history."""
        return self.audit_log.record(
            claim_id=claim_id,
            actor=officer_id,
            action="officer_override",
            payload={
                "before": {"decision": previous_decision, "payable_amount": previous_payable},
                "after": {"decision": new_decision, "payable_amount": new_payable},
                "policy_clauses": sorted(set(policy_clauses)),
                "note": note,
            },
        )
