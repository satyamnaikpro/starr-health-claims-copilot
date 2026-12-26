"""Typed models and exceptions for the SOAP Core System adapter."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


class SOAPError(RuntimeError):
    """Base error for SOAP adapter failures."""


class SOAPAuthError(SOAPError):
    """Authentication failed (invalid credentials or rejected login)."""


class SOAPSessionExpiredError(SOAPError):
    """Session token is missing, invalid, or expired."""


class SOAPCircuitOpenError(SOAPError):
    """Circuit breaker is open due to consecutive upstream failures."""


@dataclass(frozen=True)
class MemberProfile:
    """Member details fetched from Starr Health's legacy SOAP core system."""

    policy_number: str
    plan_name: str
    age: int
    sum_insured: float
    first_policy_start_date: str
    fetched_at: float
    source: str = "soap"
    member_name: str = ""
    gender: str = ""
    date_of_birth: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MemberProfile:
        return cls(
            policy_number=str(data["policy_number"]),
            plan_name=str(data["plan_name"]),
            age=int(data["age"]),
            sum_insured=float(data["sum_insured"]),
            first_policy_start_date=str(data["first_policy_start_date"]),
            fetched_at=float(data.get("fetched_at", 0.0)),
            source=str(data.get("source", "cache")),
            member_name=str(data.get("member_name", "")),
            gender=str(data.get("gender", "")),
            date_of_birth=str(data.get("date_of_birth", "")),
        )
