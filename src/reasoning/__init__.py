"""LLM clause reasoning layer and immutable audit log."""

from src.reasoning.audit_log import GENESIS_HASH, ImmutableAuditLog
from src.reasoning.models import AdjudicationResult, AuditEvent
from src.reasoning.synthesizer import (
    ReasonLLMProvider,
    resolve_decision_and_amount,
    synthesize_adjudication,
)

__all__ = [
    "GENESIS_HASH",
    "AdjudicationResult",
    "AuditEvent",
    "ImmutableAuditLog",
    "ReasonLLMProvider",
    "resolve_decision_and_amount",
    "synthesize_adjudication",
]
