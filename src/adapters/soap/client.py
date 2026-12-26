"""Resilient SOAP Core v1 client for Starr Health's legacy core system.

Matches the live Starr Health Core v1 contract (`https://d1zpa9eaxy19y4.cloudfront.net/core`):
- Namespace: `http://starrhealth.example/core/v1`
- Header: `SOAPAction: "http://starrhealth.example/core/v1/<Operation>"`
- Operations: `Login`, `GetPolicy`, `SubmitClaimDecision` (idempotent via `RequestId`),
  and `GetClaimStatus`.
- Fault handling: `SESSION_EXPIRED` (single-flight re-login), `SYSTEM_BUSY` (retry with backoff),
  `POLICY_NOT_FOUND`, `INVALID_REQUEST`.
- Proactive refresh before the 25-call / 5-minute session limit, circuit breaker,
  and in-memory + disk TTL caching.
"""

from __future__ import annotations

import json
import random
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from xml.sax.saxutils import escape as xml_escape

from src.adapters.soap.models import (
    MemberProfile,
    SOAPAuthError,
    SOAPCircuitOpenError,
    SOAPError,
    SOAPSessionExpiredError,
)
from src.config import SOAPConfig
from src.rules.policies import PLAN_ALIASES

CORE_NS = "http://starrhealth.example/core/v1"
MAX_CALLS_PER_SESSION = 24


def _build_envelope(body_xml: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        f"<soap:Body>{body_xml}</soap:Body>"
        "</soap:Envelope>"
    ).encode("utf-8")


def _xml_text(root: ET.Element, *tag_names: str) -> str | None:
    wanted = {t.lower() for t in tag_names}
    for elem in root.iter():
        local = elem.tag.split("}")[-1].lower()
        if local in wanted:
            return (elem.text or "").strip()
    return None


def _is_session_expired(status: int, body: str) -> bool:
    if status == 401 and "AuthFailed" not in body and "Invalid credentials" not in body:
        return True
    upper = body.upper()
    return "SESSION_EXPIRED" in upper or "SESSIONEXPIRED" in upper or "TOKEN EXPIRED" in upper


def _is_system_busy(body: str) -> bool:
    return "SYSTEM_BUSY" in body.upper()


def _normalize_plan_name(raw_plan: str) -> str:
    return PLAN_ALIASES.get(raw_plan.strip().lower(), raw_plan.strip())


def _resolve_soap_endpoint(raw_url: str) -> str:
    url = raw_url.strip().rstrip("/")
    if url.endswith("/core") or url.endswith("/soap"):
        return url
    # Hosted Starr sandbox exposes operations at /core.
    if "cloudfront.net" in url:
        return f"{url}/core"
    return url


@dataclass
class SOAPStats:
    logins: int = 0
    requests: int = 0
    cache_hits: int = 0
    session_refreshes: int = 0
    retries: int = 0
    failures: int = 0


class CircuitBreaker:
    """Simple thread-safe circuit breaker (CLOSED -> OPEN -> HALF_OPEN)."""

    def __init__(self, threshold: int = 5, cooldown_seconds: float = 30.0) -> None:
        self.threshold = max(1, threshold)
        self.cooldown_seconds = max(0.0, cooldown_seconds)
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: float | None = None

    @property
    def state(self) -> str:
        with self._lock:
            if self._opened_at is None:
                return "CLOSED"
            if time.monotonic() - self._opened_at >= self.cooldown_seconds:
                return "HALF_OPEN"
            return "OPEN"

    def allow_request(self) -> bool:
        return self.state != "OPEN"

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.threshold:
                self._opened_at = time.monotonic()


TransportFn = Callable[..., tuple[int, str]]


def _default_transport(url: str, payload: bytes, timeout: float, soap_action: str = "") -> tuple[int, str]:
    headers = {"Content-Type": "text/xml; charset=utf-8"}
    if soap_action:
        headers["SOAPAction"] = f'"{CORE_NS}/{soap_action}"'
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return exc.code, body


class SOAPClient:
    """Thread-safe, resilient client for Starr Health Core v1 SOAP service."""

    def __init__(
        self,
        config: SOAPConfig,
        transport: TransportFn | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self._endpoint = _resolve_soap_endpoint(config.url)
        self._transport = transport or _default_transport
        self._sleep = sleep_fn
        self._session_lock = threading.Lock()
        self._session_token: str | None = None
        self._session_generation: int = 0
        self._session_calls: int = 0
        self._cache_lock = threading.Lock()
        self._cache: dict[str, MemberProfile] = {}
        self._breaker = CircuitBreaker(
            threshold=config.circuit_breaker_threshold,
            cooldown_seconds=config.circuit_breaker_cooldown_seconds,
        )
        self.stats = SOAPStats()
        if config.cache_path:
            self._load_disk_cache(config.cache_path)

    @property
    def circuit_state(self) -> str:
        return self._breaker.state

    def _load_disk_cache(self, path: Path) -> None:
        if not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                with self._cache_lock:
                    for key, val in raw.items():
                        self._cache[key] = MemberProfile.from_dict(val)
        except (OSError, ValueError, KeyError):
            return

    def _persist_disk_cache(self) -> None:
        path = self.config.cache_path
        if not path:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with self._cache_lock:
                snapshot = {k: v.to_dict() for k, v in self._cache.items()}
            path.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
        except OSError:
            return

    def _get_cached(self, policy_number: str) -> MemberProfile | None:
        with self._cache_lock:
            profile = self._cache.get(policy_number)
            if profile is None:
                return None
            if time.time() - profile.fetched_at > self.config.cache_ttl_seconds:
                self._cache.pop(policy_number, None)
                return None
            self.stats.cache_hits += 1
            return MemberProfile(**{**profile.to_dict(), "source": "cache"})

    def _set_cached(self, profile: MemberProfile) -> None:
        with self._cache_lock:
            self._cache[profile.policy_number] = profile
        self._persist_disk_cache()

    def _backoff_delay(self, attempt: int) -> float:
        base = self.config.backoff_base_seconds * (2**attempt)
        return base + random.uniform(0.0, base * 0.25)

    def _send(self, payload: bytes, action: str) -> tuple[int, str]:
        if self._transport is _default_transport:
            return self._transport(self._endpoint, payload, self.config.timeout_seconds, action)
        try:
            return self._transport(self._endpoint, payload, self.config.timeout_seconds, action)
        except TypeError:
            return self._transport(self._endpoint, payload, self.config.timeout_seconds)

    def _call_with_retry(self, body_xml: str, action: str) -> tuple[int, str]:
        if not self._breaker.allow_request():
            raise SOAPCircuitOpenError(f"SOAP circuit breaker is OPEN for {self._endpoint}")

        payload = _build_envelope(body_xml)
        last_exc: Exception | None = None
        last_response: tuple[int, str] | None = None

        for attempt in range(self.config.max_retries + 1):
            try:
                self.stats.requests += 1
                status, body = self._send(payload, action)
                last_response = (status, body)
                if status >= 500 and not _is_session_expired(status, body):
                    if _is_system_busy(body) or status in {500, 502, 503, 504}:
                        # Only retry 500 when it's SYSTEM_BUSY (not POLICY_NOT_FOUND / INVALID_REQUEST)
                        if status == 500 and not _is_system_busy(body):
                            self._breaker.record_success()
                            return status, body
                        raise SOAPError(f"Upstream SOAP HTTP {status}")
                self._breaker.record_success()
                return status, body
            except (TimeoutError, urllib.error.URLError, OSError, SOAPError) as exc:
                last_exc = exc
                self._breaker.record_failure()
                if attempt < self.config.max_retries:
                    self.stats.retries += 1
                    self._sleep(self._backoff_delay(attempt))
                    continue

        self.stats.failures += 1
        if last_response is not None and last_response[0] >= 500:
            return last_response
        raise SOAPError(f"SOAP request failed after {self.config.max_retries + 1} attempts: {last_exc}")

    def login(self, force_refresh: bool = False, failed_generation: int | None = None) -> str:
        """Authenticate with Starr Health Core v1 using single-flight locking."""
        with self._session_lock:
            if (
                not force_refresh
                and self._session_token is not None
                and self._session_calls < MAX_CALLS_PER_SESSION
            ):
                return self._session_token
            if (
                failed_generation is not None
                and self._session_generation > failed_generation
                and self._session_token is not None
            ):
                return self._session_token

            if not self.config.username or not self.config.password:
                raise SOAPAuthError("SOAP_USERNAME and SOAP_PASSWORD must be configured via env vars")

            body_xml = (
                f'<Login xmlns="{CORE_NS}">'
                f"<Username>{xml_escape(self.config.username)}</Username>"
                f"<Password>{xml_escape(self.config.password)}</Password>"
                "</Login>"
            )
            status, body = self._call_with_retry(body_xml, action="Login")
            if status != 200:
                raise SOAPAuthError(f"SOAP login failed with HTTP {status}")
            root = ET.fromstring(body)
            token = _xml_text(root, "SessionToken", "session_token")
            if not token:
                fault = _xml_text(root, "faultstring") or "Missing SessionToken in LoginResponse"
                raise SOAPAuthError(f"SOAP login failed: {fault}")

            if self._session_token is not None:
                self.stats.session_refreshes += 1
            self._session_token = token
            self._session_generation += 1
            self._session_calls = 0
            self.stats.logins += 1
            return token

    def _call_authenticated(self, action: str, inner_xml_fn: Callable[[str], str]) -> tuple[int, str]:
        for auth_attempt in range(2):
            token = self.login()
            with self._session_lock:
                gen = self._session_generation
                self._session_calls += 1

            status, body = self._call_with_retry(inner_xml_fn(token), action=action)
            if _is_session_expired(status, body):
                if auth_attempt == 0:
                    self.login(force_refresh=True, failed_generation=gen)
                    continue
                raise SOAPSessionExpiredError("SOAP session expired and re-authentication failed")
            return status, body
        raise SOAPSessionExpiredError(f"Unable to authenticate for {action}")

    def get_member_details(self, policy_number: str, use_cache: bool = True) -> MemberProfile:
        """Fetch policy/member details via `GetPolicy` with caching and auto-reauth."""
        policy_number = policy_number.strip()
        if not policy_number:
            raise ValueError("policy_number must be non-empty")

        if use_cache:
            cached = self._get_cached(policy_number)
            if cached is not None:
                return cached

        status, body = self._call_authenticated(
            "GetPolicy",
            lambda tok: (
                f'<GetPolicy xmlns="{CORE_NS}">'
                f"<SessionToken>{xml_escape(tok)}</SessionToken>"
                f"<PolicyNumber>{xml_escape(policy_number)}</PolicyNumber>"
                "</GetPolicy>"
            ),
        )
        if status != 200:
            raise SOAPError(f"GetPolicy failed for {policy_number}: HTTP {status}")

        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            raise SOAPError(f"Malformed SOAP XML response for {policy_number}: {exc}") from exc

        raw_plan = _xml_text(root, "Plan", "plan_name")
        age = _xml_text(root, "Age")
        sum_insured = _xml_text(root, "SumInsured", "sum_insured")
        start_date = _xml_text(root, "FirstPolicyStartDate", "first_policy_start_date")
        if not all([raw_plan, age, sum_insured, start_date]):
            fault = _xml_text(root, "faultstring") or "Incomplete policy fields"
            raise SOAPError(f"Invalid GetPolicy payload for {policy_number}: {fault}")

        profile = MemberProfile(
            policy_number=policy_number,
            plan_name=_normalize_plan_name(raw_plan or ""),
            age=int(age or "0"),
            sum_insured=float(sum_insured or "0"),
            first_policy_start_date=start_date or "",
            fetched_at=time.time(),
            source="soap",
            member_name=_xml_text(root, "MemberName") or "",
            gender=_xml_text(root, "Gender") or "",
            date_of_birth=_xml_text(root, "DateOfBirth") or "",
        )
        self._set_cached(profile)
        return profile

    def submit_claim_decision(
        self,
        claim_id: str,
        decision: str,
        payable_amount: float,
        remarks: str,
        request_id: str,
    ) -> dict[str, str]:
        """Push an idempotent adjudication decision to Core v1 (`SubmitClaimDecision`)."""
        status, body = self._call_authenticated(
            "SubmitClaimDecision",
            lambda tok: (
                f'<SubmitClaimDecision xmlns="{CORE_NS}">'
                f"<SessionToken>{xml_escape(tok)}</SessionToken>"
                f"<ClaimId>{xml_escape(claim_id)}</ClaimId>"
                f"<Decision>{xml_escape(decision.upper())}</Decision>"
                f"<PayableAmount>{round(float(payable_amount))}</PayableAmount>"
                f"<Remarks>{xml_escape(remarks[:500])}</Remarks>"
                f"<RequestId>{xml_escape(request_id)}</RequestId>"
                "</SubmitClaimDecision>"
            ),
        )
        if status != 200:
            raise SOAPError(f"SubmitClaimDecision failed for {claim_id}: HTTP {status}")
        root = ET.fromstring(body)
        return {
            "reference_number": _xml_text(root, "ReferenceNumber") or "",
            "status": _xml_text(root, "Status") or "",
        }

    def get_claim_status(self, claim_id: str) -> dict[str, Any]:
        """Reconcile claim status from Core v1 (`GetClaimStatus`)."""
        status, body = self._call_authenticated(
            "GetClaimStatus",
            lambda tok: (
                f'<GetClaimStatus xmlns="{CORE_NS}">'
                f"<SessionToken>{xml_escape(tok)}</SessionToken>"
                f"<ClaimId>{xml_escape(claim_id)}</ClaimId>"
                "</GetClaimStatus>"
            ),
        )
        if status != 200:
            raise SOAPError(f"GetClaimStatus failed for {claim_id}: HTTP {status}")
        root = ET.fromstring(body)
        payable = _xml_text(root, "PayableAmount")
        return {
            "status": _xml_text(root, "Status") or "",
            "reference_number": _xml_text(root, "ReferenceNumber") or "",
            "payable_amount": float(payable) if payable else 0.0,
        }

    def prefetch_members(self, policy_numbers: list[str]) -> dict[str, MemberProfile]:
        """Sequentially prefetch and cache unique policy numbers."""
        results: dict[str, MemberProfile] = {}
        for pol in dict.fromkeys(p.strip() for p in policy_numbers if p.strip()):
            results[pol] = self.get_member_details(pol)
        return results
