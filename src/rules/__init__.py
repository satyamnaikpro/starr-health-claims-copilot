"""Deterministic policy rules engine (Smart, Family Floater, Senior Care)."""

from src.rules.engine import REQUIRED_DOC_TYPES, check_required_documents, evaluate_claim_rules
from src.rules.models import CalculationStep, RuleEvaluation
from src.rules.policies import (
    MAX_COMBINED_COPAY_RATE,
    NON_NETWORK_COPAY_RATE,
    POLICY_REGISTRY,
    V2_EFFECTIVE_DATE,
    PolicyConfig,
    classify_claim_type,
    get_policy_config,
    resolve_rules_version,
)

__all__ = [
    "MAX_COMBINED_COPAY_RATE",
    "NON_NETWORK_COPAY_RATE",
    "POLICY_REGISTRY",
    "REQUIRED_DOC_TYPES",
    "V2_EFFECTIVE_DATE",
    "CalculationStep",
    "PolicyConfig",
    "RuleEvaluation",
    "check_required_documents",
    "classify_claim_type",
    "evaluate_claim_rules",
    "get_policy_config",
    "resolve_rules_version",
]
