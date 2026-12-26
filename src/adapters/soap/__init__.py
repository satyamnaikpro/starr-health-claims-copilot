"""SOAP Core System adapter (session management, retry/backoff, caching)."""

from src.adapters.soap.client import CircuitBreaker, SOAPClient, SOAPStats
from src.adapters.soap.models import (
    MemberProfile,
    SOAPAuthError,
    SOAPCircuitOpenError,
    SOAPError,
    SOAPSessionExpiredError,
)

__all__ = [
    "CircuitBreaker",
    "MemberProfile",
    "SOAPAuthError",
    "SOAPCircuitOpenError",
    "SOAPClient",
    "SOAPError",
    "SOAPSessionExpiredError",
    "SOAPStats",
]
