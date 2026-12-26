"""Local mock SOAP server mimicking Starr Health Core v1.

Features:
- Simulated 2–6s latency (configurable via MOCK_SOAP_FAST=1 or min_delay/max_delay).
- Session authentication configured via environment variables with expiring tokens.
- Supports Core v1 operations: Login, GetPolicy, SubmitClaimDecision (idempotent
  via RequestId), and GetClaimStatus.
- Emits SESSION_EXPIRED faults on expired/missing tokens.
"""

from __future__ import annotations

import hashlib
import os
import random
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

CORE_NS = "http://starrhealth.example/core/v1"

SEEDED_MEMBERS: dict[str, dict[str, Any]] = {
    "STH2400074": {
        "plan_name": "SMART",
        "member_name": "Geeta Menon",
        "age": 52,
        "gender": "F",
        "dob": "1974-03-09",
        "sum_insured": 500000,
        "first_policy_start_date": "2024-01-20",
    },
    "STH2401147": {
        "plan_name": "FAMILY",
        "member_name": "Dinesh Naidu",
        "age": 38,
        "gender": "M",
        "dob": "1988-05-12",
        "sum_insured": 500000,
        "first_policy_start_date": "2023-01-10",
    },
    "STH2402405": {
        "plan_name": "SMART",
        "member_name": "Venkat Pillai",
        "age": 55,
        "gender": "M",
        "dob": "1971-08-01",
        "sum_insured": 300000,
        "first_policy_start_date": "2021-07-01",
    },
    "STH2400222": {
        "plan_name": "SENIOR",
        "member_name": "Lalitha Bhatt",
        "age": 66,
        "gender": "F",
        "dob": "1960-11-20",
        "sum_insured": 500000,
        "first_policy_start_date": "2020-11-20",
    },
}

PLANS = ["SMART", "FAMILY", "SENIOR"]


def _fallback_member(policy_number: str) -> dict[str, Any]:
    digest = int(hashlib.sha256(policy_number.encode("utf-8")).hexdigest()[:8], 16)
    plan = PLANS[digest % len(PLANS)]
    age = 62 + (digest % 15) if plan == "SENIOR" else 25 + (digest % 45)
    si = [300000, 500000, 750000, 1000000][digest % 4]
    return {
        "plan_name": plan,
        "member_name": f"Member {policy_number}",
        "age": age,
        "gender": "M",
        "dob": "1975-01-01",
        "sum_insured": si,
        "first_policy_start_date": "2022-05-01",
    }


def _soap_envelope(body_xml: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/" xmlns:core="{CORE_NS}">'
        f"<soap:Body>{body_xml}</soap:Body>"
        "</soap:Envelope>"
    ).encode("utf-8")


def _soap_fault(code: str, message: str) -> bytes:
    return _soap_envelope(
        f"<soap:Fault><faultcode>{code}</faultcode><faultstring>{message}</faultstring></soap:Fault>"
    )


def _find_text(root: ET.Element, *tag_names: str) -> str | None:
    wanted = {t.lower() for t in tag_names}
    for elem in root.iter():
        if elem.tag.split("}")[-1].lower() in wanted:
            return (elem.text or "").strip()
    return None


class MockSOAPState:
    """Thread-safe session & idempotent decision store for the mock SOAP server."""

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        session_ttl_seconds: float = 30.0,
        min_delay: float = 2.0,
        max_delay: float = 6.0,
    ) -> None:
        self.username = username if username is not None else os.getenv("SOAP_USERNAME", "sandbox")
        self.password = password if password is not None else os.getenv("SOAP_PASSWORD", "")
        self.session_ttl_seconds = session_ttl_seconds
        self.min_delay = min_delay
        self.max_delay = max_delay
        self._lock = threading.Lock()
        self._sessions: dict[str, float] = {}
        self._by_request_id: dict[str, dict[str, Any]] = {}
        self._by_claim_id: dict[str, dict[str, Any]] = {}

    def create_session(self) -> str:
        token = f"tok-{uuid.uuid4().hex[:12]}"
        with self._lock:
            self._sessions[token] = time.monotonic() + self.session_ttl_seconds
        return token

    def validate_session(self, token: str | None) -> bool:
        if not token:
            return False
        with self._lock:
            expiry = self._sessions.get(token)
            if expiry is None or time.monotonic() > expiry:
                self._sessions.pop(token, None)
                return False
            return True

    def submit_decision(
        self,
        claim_id: str,
        decision: str,
        payable: str,
        request_id: str,
    ) -> dict[str, Any]:
        with self._lock:
            if request_id and request_id in self._by_request_id:
                return self._by_request_id[request_id]
            rec = {
                "reference_number": f"REF-{uuid.uuid4().hex[:8].upper()}",
                "status": decision.upper(),
                "payable_amount": payable,
                "claim_id": claim_id,
            }
            if request_id:
                self._by_request_id[request_id] = rec
            self._by_claim_id[claim_id] = rec
            return rec

    def get_status(self, claim_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._by_claim_id.get(claim_id)


def make_handler(state: MockSOAPState) -> type[BaseHTTPRequestHandler]:
    class MockSOAPHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            if os.getenv("MOCK_SOAP_VERBOSE") == "1":
                super().log_message(format, *args)

        def _simulate_latency(self) -> None:
            if state.max_delay > 0:
                time.sleep(random.uniform(state.min_delay, state.max_delay))

        def _send_xml(self, status: int, payload: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/xml; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self) -> None:  # noqa: N802
            self._simulate_latency()
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length)
            try:
                root = ET.fromstring(raw_body)
            except ET.ParseError:
                self._send_xml(400, _soap_fault("INVALID_REQUEST", "Malformed SOAP XML"))
                return

            user = _find_text(root, "Username")
            if user is not None:
                pwd = _find_text(root, "Password")
                if user == state.username and pwd == state.password:
                    token = state.create_session()
                    self._send_xml(
                        200,
                        _soap_envelope(
                            f"<core:LoginResponse><core:SessionToken>{token}</core:SessionToken>"
                            f"<core:ExpiresInSeconds>{int(state.session_ttl_seconds)}</core:ExpiresInSeconds>"
                            "</core:LoginResponse>"
                        ),
                    )
                else:
                    self._send_xml(401, _soap_fault("Client.AuthFailed", "Invalid credentials"))
                return

            token = _find_text(root, "SessionToken", "session_token") or self.headers.get("X-Session-Token")
            if not state.validate_session(token):
                self._send_xml(401, _soap_fault("SESSION_EXPIRED", "SESSION_EXPIRED"))
                return

            policy_number = _find_text(root, "PolicyNumber", "policy_number")
            if policy_number is not None:
                member = SEEDED_MEMBERS.get(policy_number) or _fallback_member(policy_number)
                body = (
                    "<core:GetPolicyResponse><core:Policy>"
                    f"<core:PolicyNumber>{policy_number}</core:PolicyNumber>"
                    f"<core:Plan>{member['plan_name']}</core:Plan>"
                    f"<core:MemberName>{member['member_name']}</core:MemberName>"
                    f"<core:Age>{member['age']}</core:Age>"
                    f"<core:Gender>{member['gender']}</core:Gender>"
                    f"<core:DateOfBirth>{member['dob']}</core:DateOfBirth>"
                    f"<core:SumInsured>{member['sum_insured']}</core:SumInsured>"
                    f"<core:FirstPolicyStartDate>{member['first_policy_start_date']}</core:FirstPolicyStartDate>"
                    "</core:Policy></core:GetPolicyResponse>"
                )
                self._send_xml(200, _soap_envelope(body))
                return

            decision = _find_text(root, "Decision")
            claim_id = _find_text(root, "ClaimId")
            if decision is not None and claim_id is not None:
                payable = _find_text(root, "PayableAmount") or "0"
                req_id = _find_text(root, "RequestId") or ""
                rec = state.submit_decision(claim_id, decision, payable, req_id)
                self._send_xml(
                    200,
                    _soap_envelope(
                        "<core:SubmitClaimDecisionResponse>"
                        f"<core:ReferenceNumber>{rec['reference_number']}</core:ReferenceNumber>"
                        f"<core:Status>{rec['status']}</core:Status>"
                        "</core:SubmitClaimDecisionResponse>"
                    ),
                )
                return

            if claim_id is not None:
                rec = state.get_status(claim_id)
                if not rec:
                    self._send_xml(404, _soap_fault("INVALID_REQUEST", f"Claim {claim_id} not found"))
                    return
                self._send_xml(
                    200,
                    _soap_envelope(
                        "<core:GetClaimStatusResponse>"
                        f"<core:Status>{rec['status']}</core:Status>"
                        f"<core:ReferenceNumber>{rec['reference_number']}</core:ReferenceNumber>"
                        f"<core:PayableAmount>{rec['payable_amount']}</core:PayableAmount>"
                        "</core:GetClaimStatusResponse>"
                    ),
                )
                return

            self._send_xml(400, _soap_fault("INVALID_REQUEST", "Unsupported SOAP operation"))

    return MockSOAPHandler


def start_mock_server(
    host: str = "127.0.0.1",
    port: int = 8099,
    username: str | None = None,
    password: str | None = None,
    session_ttl_seconds: float = 30.0,
    min_delay: float = 2.0,
    max_delay: float = 6.0,
) -> tuple[ThreadingHTTPServer, threading.Thread, MockSOAPState]:
    state = MockSOAPState(
        username=username,
        password=password,
        session_ttl_seconds=session_ttl_seconds,
        min_delay=min_delay,
        max_delay=max_delay,
    )
    server = ThreadingHTTPServer((host, port), make_handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, state


if __name__ == "__main__":
    fast = os.getenv("MOCK_SOAP_FAST", "0") == "1"
    min_d = 0.0 if fast else float(os.getenv("MOCK_SOAP_MIN_DELAY", "2.0"))
    max_d = 0.0 if fast else float(os.getenv("MOCK_SOAP_MAX_DELAY", "6.0"))
    ttl = float(os.getenv("MOCK_SESSION_TTL_SECONDS", "300.0"))
    port = int(os.getenv("MOCK_SOAP_PORT", "8099"))

    srv, _, _ = start_mock_server(
        port=port, session_ttl_seconds=ttl, min_delay=min_d, max_delay=max_d
    )
    print(f"Mock SOAP server listening on http://127.0.0.1:{port}/core (delay={min_d}-{max_d}s, ttl={ttl}s)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()
