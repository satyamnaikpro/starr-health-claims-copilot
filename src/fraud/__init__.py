"""Fraud, tampering, and cross-document inconsistency detection."""

from src.fraud.detector import CrossClaimIndex, detect_fraud_and_inconsistencies
from src.fraud.models import FraudReport, FraudSignal

__all__ = [
    "CrossClaimIndex",
    "FraudReport",
    "FraudSignal",
    "detect_fraud_and_inconsistencies",
]
